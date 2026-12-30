"""Shared connection objects and the asyncio transport core.

Everything here is about *reaching* a device — endpoints, credentials, auth,
retries, the circuit breaker and fault classification. The ONVIF operations
themselves live in :mod:`onveef.aops` and are mixed in by
:class:`~onveef.aclient.AsyncOnvifClient`.
"""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, TypeVar

import httpx2

from onveef import breaker, envelopes, parsers, urls
from onveef.exceptions import (
    OnvifAuthError,
    OnvifCapabilityMissingError,
    OnvifError,
    OnvifFaultError,
    OnvifNotConfiguredError,
    OnvifOperationNotSupportedError,
    OnvifPermissionError,
    OnvifServiceUnavailableError,
    OnvifTimeoutError,
    OnvifTransportError,
)
from onveef.transport import (
    _CLOCK_RESYNC_INTERVAL_S,
    _CLOCK_RESYNC_MIN_S,
    _CONTENT_TYPES,
    _DEFAULT_DEVICE_PATH,
    _LONG_POLL_GRACE_S,
    _NOAUTH_OPERATIONS,
    _PRE_AUTH_OPERATIONS,
    AUTH_REFUSAL_COOLDOWN_S,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_S,
    DEFAULT_USER_AGENT,
    ClockResyncCallback,
    OnvifCredentials,
    OnvifEndpoint,
    _connect_error,
    _device_utc,
    _fault_error,
    _held_login_error,
    _hopeless,
    _is_idempotent,
    _not_onvif_error,
    _speaks_onvif,
    _unreachable,
)

logger = logging.getLogger("onveef")

UTC = timezone.utc  # the object datetime.UTC names on Python 3.11+
_AsyncT = TypeVar("_AsyncT", bound="AsyncTransport")  # typing.Self is Python 3.11+


class AsyncTransport:
    """The transport half of :class:`~onveef.aclient.AsyncOnvifClient`.

    Holds the endpoint, credentials and HTTP client, and turns a service key plus a
    SOAP body into a response string — auth, clock-skew recovery, content-type
    negotiation, retries, the circuit breaker and fault classification included.
    """

    def __init__(
        self,
        host: str | None = None,
        port: int = 80,
        username: str = "",
        password: str = "",
        *,
        use_https: bool = False,
        device_path: str = _DEFAULT_DEVICE_PATH,
        endpoint: OnvifEndpoint | None = None,
        credentials: OnvifCredentials | None = None,
        auto_discover: bool | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        connect_timeout_s: float | None = None,
        read_timeout_s: float | None = None,
        verify_tls: bool | str | ssl.SSLContext = True,
        rewrite_host: bool = True,
        breaker_key: str | None = None,
        breaker_window_s: float = 60.0,
        breaker_threshold: int = 3,
        breaker_open_s: float = 30.0,
        password_text: bool = False,
        password_text_fallback: bool = False,
        ws_timestamp: bool = False,
        http_auth: str = "auto",
        retries: int = 2,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: httpx2.AsyncBaseTransport | None = None,
        proxy: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
        clock_offset_s: float | None = None,
        on_clock_resync: ClockResyncCallback | None = None,
        auth_refusal_cooldown_s: float = AUTH_REFUSAL_COOLDOWN_S,
        ws_security_with_http_auth: bool = False,
    ) -> None:
        if endpoint is None:
            if not host:
                raise OnvifNotConfiguredError(
                    "Provide host=... (e.g. '192.168.1.64') or a pre-built endpoint=..."
                )
            endpoint = OnvifEndpoint.for_host(
                host, port=port, use_https=use_https, device_path=device_path
            )
            auto_discover = True if auto_discover is None else auto_discover
        else:
            auto_discover = False if auto_discover is None else auto_discover
        if credentials is None:
            credentials = OnvifCredentials(username, password)

        self._endpoint = endpoint
        self._credentials = credentials
        self._timeout_s = timeout_s
        self._timeout = httpx2.Timeout(
            timeout_s,
            connect=connect_timeout_s if connect_timeout_s is not None else timeout_s,
            read=read_timeout_s if read_timeout_s is not None else timeout_s,
        )
        self._verify_tls = verify_tls
        self._http_auth = http_auth
        self._retries = max(0, retries)
        self._max_response_bytes = max_response_bytes
        self._breaker_key = breaker_key
        self._breaker = (
            breaker.CircuitBreaker(
                window_s=breaker_window_s, threshold=breaker_threshold, open_s=breaker_open_s
            )
            if breaker_key is not None
            else None
        )
        self._password_text = password_text
        self._password_text_fallback = password_text_fallback
        self._ws_timestamp = ws_timestamp
        self._auto_discover = auto_discover
        self._rewrite_host = rewrite_host
        self._discovered = False
        self._discovery_attempts = 0
        self._discovery_error: OnvifError | None = None
        self._clock_offset_s = float(clock_offset_s or 0.0)
        self._clock_due = float("-inf" if clock_offset_s is None else "inf")
        self._on_clock_resync = on_clock_resync
        self._clock_checked_at = float("-inf")
        self._clock_attempts = 0
        self._clock_error: OnvifError | None = None
        self._sticky_http_auth: httpx2.Auth | None = None
        self._ws_security_with_http_auth = ws_security_with_http_auth
        self._auth_refusal_cooldown_s = auth_refusal_cooldown_s
        self._login = (credentials.username, credentials.password)
        self._refused_at: float | None = None
        self._login_proven = False
        self._answered = False
        self._clock_lock = asyncio.Lock()
        self._discover_lock = asyncio.Lock()
        self._owns_client = http_client is None
        self._client = http_client or httpx2.AsyncClient(
            timeout=self._timeout,
            verify=verify_tls,
            headers={"User-Agent": user_agent},
            follow_redirects=False,
            transport=transport,
            proxy=proxy,
        )

    async def __aenter__(self: _AsyncT) -> _AsyncT:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying async pool, unless the client was supplied by the caller."""
        if self._owns_client:
            await self._client.aclose()

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(device_xaddr={self._endpoint.device_xaddr!r}, "
            f"username={self._credentials.username!r}, "
            f"services={sorted(self._endpoint.services)})"
        )

    def local_address(self) -> str:
        """Return the host this client connects to, used as the host-rewrite reference."""
        return urls.host_of(self._endpoint.device_xaddr)

    def _fix_url(self, url: str) -> str:
        """Re-point a device-reported URL at the address we reached the device on."""
        if not self._rewrite_host:
            return url
        return urls.rewrite_host(url, self._endpoint.device_xaddr)

    @property
    def endpoint(self) -> OnvifEndpoint:
        """The current endpoint (base URL + discovered service map)."""
        return self._endpoint

    def set_endpoint(self, endpoint: OnvifEndpoint) -> None:
        """Replace the endpoint (e.g. after discovering services yourself)."""
        self._endpoint = endpoint

    @property
    def credentials(self) -> OnvifCredentials:
        """The credentials this client authenticates with."""
        return self._credentials

    @property
    def clock_offset_s(self) -> float:
        """Seconds the device's clock is ahead of this host's (negative when behind).

        See :attr:`onveef.client.OnvifClient.clock_offset_s`.
        """
        return self._clock_offset_s

    @property
    def login_proven(self) -> bool:
        """Whether the device has accepted a request signed by this client.

        See :attr:`onveef.client.OnvifClient.login_proven`.
        """
        return self._login_proven

    async def connect(self: _AsyncT) -> _AsyncT:
        """Eagerly discover the device's services and return ``self`` for chaining.

        See :meth:`onveef.client.OnvifClient.connect`.
        """
        await self._discover_once()
        return self

    async def get_capabilities(self) -> dict[str, str]:
        """Return the device's advertised capability service URLs."""
        xml = await self.call(
            service="device",
            operation="GetCapabilities",
            body_inner=envelopes.device_get_capabilities(),
        )
        return parsers.parse_capabilities(xml)

    async def get_services(self) -> dict[str, str]:
        """Return the device's per-service XAddr map from ``GetServices``."""
        xml = await self.call(
            service="device",
            operation="GetServices",
            body_inner=envelopes.device_get_services(include_capability=False),
        )
        return parsers.parse_services(xml)

    async def discover_services(self) -> dict[str, str]:
        """Discover per-service XAddrs, preferring ``GetServices`` and falling back to caps.

        Unless ``rewrite_host=False`` was passed, every XAddr is re-pointed at the address
        this client reached the device on, so devices that advertise their own unreachable
        address (NAT, port forward, Docker bridge, stale DHCP lease) still work.
        """
        try:
            services = await self.get_services()
            if not services:
                services = await self.get_capabilities()
        except OnvifFaultError:
            services = await self.get_capabilities()
        if not self._rewrite_host:
            return services
        return urls.rewrite_service_map(services, self._endpoint.device_xaddr)

    async def get_system_date_time(self) -> dict[str, Any]:
        """Return the device's system date/time (UTC and local).

        Sent without WS-Security first, like :meth:`onveef.client.OnvifClient.get_system_date_time`.
        """
        xml = await self.call(
            service="device",
            operation="GetSystemDateAndTime",
            body_inner=envelopes.device_get_system_date_time(),
            require_auth=False,
        )
        return parsers.parse_system_datetime(xml)

    async def _discover_once(self) -> None:
        """Find the device's services, once.

        See :meth:`onveef.transport.SyncTransport._discover_once`.
        """
        if self._discovered:
            return
        seen = self._discovery_attempts
        async with self._discover_lock:
            if not self._discovered and self._discovery_attempts == seen:
                error: OnvifError | None = None
                services: dict[str, str] = {}
                try:
                    services = await self.discover_services()
                except (OnvifFaultError, OnvifOperationNotSupportedError):
                    pass
                except OnvifError as exc:
                    error = exc
                if services:
                    known = {k: v for k, v in self._endpoint.services.items() if v}
                    self._endpoint = OnvifEndpoint(
                        self._endpoint.device_xaddr, services={**services, **known}
                    )
                self._discovery_error = error
                self._discovered = error is None
                self._discovery_attempts += 1
            failed = self._discovery_error
        if failed is not None and _unreachable(failed):
            raise failed

    def _missing(self, message: str) -> OnvifError:
        """Why a service has no address: it is not offered, or the device could not be asked."""
        if self._discovery_error is None:
            return OnvifCapabilityMissingError(message)
        return self._discovery_error.with_traceback(None)

    async def _has(self, service: str) -> bool:
        """Whether the device advertises ``service``, running auto-discovery first if needed."""
        if not self._endpoint.has(service) and self._auto_discover and not self._discovered:
            await self._discover_once()
        return self._endpoint.has(service)

    async def _ensure(self, service: str) -> None:
        """Run auto-discovery if ``service`` (other than ``device``) is not yet resolved."""
        if (
            service != "device"
            and not self._endpoint.has(service)
            and self._auto_discover
            and not self._discovered
        ):
            await self._discover_once()

    def require(self, service: str) -> str:
        """Resolve a service key to its XAddr (discovery must already have run for it).

        Raises:
            OnvifCapabilityMissingError: if the device does not advertise the service.
        """
        url = self._endpoint.url(service)
        if url:
            return url
        raise self._missing(f"Device does not advertise the '{service}' ONVIF service.")

    async def _media_service(self) -> tuple[str, bool]:
        """Return the preferred media service key and whether it is Media2."""
        if await self._has("media"):
            return "media", False
        if self._endpoint.has("media2"):
            return "media2", True
        raise self._missing("Device does not advertise a Media service.")

    async def _relay_service(self) -> tuple[str, bool]:
        """Return the relay-capable service key and whether it is the DeviceIO service."""
        if await self._has("deviceio"):
            return "deviceio", True
        return "device", False

    async def _require_media1(self, operation: str) -> None:
        if not await self._has("media"):
            raise self._missing(f"{operation} requires the legacy Media service.")

    def _record_failure(self) -> None:
        if self._breaker is not None and self._breaker_key is not None:
            self._breaker.record_failure(self._breaker_key)

    def _record_success(self) -> None:
        if self._breaker is not None and self._breaker_key is not None:
            self._breaker.record_success(self._breaker_key)

    def _breaker_open(self) -> bool:
        return (
            self._breaker is not None
            and self._breaker_key is not None
            and self._breaker.is_open(self._breaker_key)
        )

    def _http_auth_for(self, challenge: str) -> httpx2.Auth | None:
        if self._http_auth == "none" or not self._credentials.configured:
            return None
        want = self._http_auth
        if want == "auto":
            offered = challenge.lower()
            want = next((kind for kind in ("digest", "basic") if kind in offered), "none")
        if want == "digest":
            return httpx2.DigestAuth(self._credentials.username, self._credentials.password)
        if want == "basic":
            return httpx2.BasicAuth(self._credentials.username, self._credentials.password)
        return None

    async def _raw_post(
        self,
        *,
        url: str,
        content_type: str,
        envelope: str,
        auth: httpx2.Auth | None,
        read_timeout_s: float | None,
    ) -> tuple[int, str, str]:
        timeout = (
            self._timeout
            if read_timeout_s is None
            else httpx2.Timeout(
                connect=self._timeout.connect,
                read=read_timeout_s,
                write=self._timeout.write,
                pool=self._timeout.pool,
            )
        )
        async with self._client.stream(
            "POST",
            url,
            content=envelope,
            headers={"Content-Type": content_type},
            timeout=timeout,
            auth=auth,
        ) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > self._max_response_bytes:
                    raise OnvifTransportError(
                        f"ONVIF response exceeded the {self._max_response_bytes}-byte cap."
                    )
            encoding = response.encoding or "utf-8"
            try:
                text = bytes(body).decode(encoding, errors="replace")
            except LookupError:
                text = bytes(body).decode("utf-8", errors="replace")
            return response.status_code, text, response.headers.get("WWW-Authenticate", "")

    async def _post_soap(
        self,
        *,
        url: str,
        envelope: str,
        content_type: str,
        read_timeout_s: float | None = None,
        bare: str | None = None,
    ) -> tuple[int, str]:
        """POST one envelope, answering an HTTP ``401`` challenge if the request may log in.

        See :meth:`onveef.transport.SyncTransport._post_soap`.
        """
        auth = None if bare is None else self._sticky_http_auth
        status, text, challenge = await self._raw_post(
            url=url,
            content_type=content_type,
            envelope=envelope if auth is None or bare is None else bare,
            auth=auth,
            read_timeout_s=read_timeout_s,
        )
        if status != 401 or bare is None:
            return status, text
        if auth is not None:
            self._sticky_http_auth = None
            return status, text
        auth = self._http_auth_for(challenge)
        if auth is None:
            return status, text
        status, text, _ = await self._raw_post(
            url=url,
            content_type=content_type,
            envelope=bare,
            auth=auth,
            read_timeout_s=read_timeout_s,
        )
        if status != 401:
            self._sticky_http_auth = auth
        return status, text

    def _backoff(self, attempt: int) -> float:
        jitter = 0.5 + random.random()
        return float(min(2.0, 0.25 * (2**attempt)) * jitter)

    async def _send_cycle(
        self,
        *,
        xaddr: str,
        operation: str,
        envelope: str,
        read_timeout_s: float | None = None,
        bare: str | None = None,
    ) -> str:
        last_status = 0
        last_text = ""
        for ct in _CONTENT_TYPES:
            try:
                status, text = await self._post_soap(
                    url=xaddr,
                    envelope=envelope,
                    content_type=ct,
                    read_timeout_s=read_timeout_s,
                    bare=bare,
                )
            except (httpx2.ConnectTimeout, httpx2.ConnectError) as exc:
                self._record_failure()
                raise _connect_error(exc, operation, answered=self._answered) from exc
            except httpx2.TimeoutException as exc:
                if read_timeout_s is None:
                    self._record_failure()
                raise OnvifTimeoutError(f"ONVIF call '{operation}' timed out: {exc}") from exc
            except httpx2.HTTPError as exc:
                self._record_failure()
                raise OnvifTransportError(f"ONVIF transport error: {exc}", retryable=True) from exc
            except OnvifTransportError:
                self._record_failure()
                raise
            last_status, last_text = status, text
            if status in (400, 415) and not parsers.has_soap_fault(text):
                continue
            if 300 <= status < 400:
                self._record_failure()
                raise OnvifTransportError(
                    f"ONVIF call '{operation}' was redirected (HTTP {status}); "
                    "point the endpoint at the final URL (e.g. https)."
                )
            if status == 401:
                raise OnvifAuthError(f"ONVIF call '{operation}' was unauthorized.")
            if status == 503:
                self._record_failure()
                raise OnvifServiceUnavailableError(
                    f"ONVIF call '{operation}' unavailable (HTTP 503)."
                )
            if status >= 500 and not parsers.has_soap_fault(text):
                self._record_failure()
                raise OnvifTransportError(
                    f"ONVIF call '{operation}' returned HTTP {status}.", retryable=True
                )
            if parsers.has_soap_fault(text):
                self._answered = True
                raise _fault_error(operation, text, login_proven=self._login_proven)
            if not _speaks_onvif(status, text, operation, answered=self._answered):
                self._record_failure()
                raise _not_onvif_error(operation, status)
            self._record_success()
            self._answered = True
            return text
        self._record_failure()
        if last_status == 0:
            raise OnvifTransportError(f"ONVIF call '{operation}' transport failed.")
        raise OnvifTransportError(
            f"ONVIF call '{operation}' returned HTTP {last_status}: {last_text[:200]}"
        )

    async def _call_raw(
        self,
        *,
        xaddr: str,
        operation: str,
        body_inner: str,
        with_auth: bool,
        password_text: bool | None = None,
        read_timeout_s: float | None = None,
        retry_timeouts: bool = True,
    ) -> str:
        if self._breaker_open():
            raise OnvifTransportError(
                f"ONVIF call '{operation}' skipped: device circuit breaker open "
                "(recent transport failures)."
            )
        text_mode = self._password_text if password_text is None else password_text
        long_poll = read_timeout_s is not None
        max_attempts = 1 if long_poll or not _is_idempotent(operation) else self._retries + 1
        transient: OnvifError | None = None
        for attempt in range(max_attempts):
            envelope = envelopes.build_envelope(
                body_inner,
                username=self._credentials.username if with_auth else "",
                password=self._credentials.password if with_auth else "",
                clock_offset_s=self._clock_offset_s if with_auth else 0.0,
                use_password_text=text_mode if with_auth else False,
                add_timestamp=self._ws_timestamp if with_auth else False,
            )
            try:
                return await self._send_cycle(
                    xaddr=xaddr,
                    operation=operation,
                    envelope=envelope,
                    read_timeout_s=read_timeout_s,
                    bare=self._http_auth_envelope(envelope, body_inner) if with_auth else None,
                )
            except OnvifServiceUnavailableError as exc:
                transient = exc
            except OnvifTransportError as exc:
                timed_out = isinstance(exc, OnvifTimeoutError)
                if not exc.retryable or (timed_out and not retry_timeouts):
                    raise
                transient = exc
            if attempt + 1 < max_attempts:
                logger.debug(
                    "onveef: retrying '%s' after transient error (attempt %d/%d)",
                    operation,
                    attempt + 2,
                    max_attempts,
                )
                await asyncio.sleep(self._backoff(attempt))
        assert transient is not None
        raise transient

    def _http_auth_envelope(
        self, signed: str, body_inner: str, *, wsa_action: str = "", wsa_to: str = ""
    ) -> str | None:
        """The envelope to send with HTTP auth instead of ``signed``; ``None`` without a login."""
        if not self._credentials.configured:
            return None
        if self._ws_security_with_http_auth:
            return signed
        return envelopes.build_envelope(body_inner, wsa_action=wsa_action, wsa_to=wsa_to)

    async def call(
        self,
        *,
        service: str,
        operation: str,
        body_inner: str,
        require_auth: bool | None = None,
        read_timeout_s: float | None = None,
    ) -> str:
        """Send one SOAP operation and return the raw response XML (advanced/escape hatch).

        Handles auth (WS-Security digest, clock-skew resync, optional plaintext fallback),
        content-type negotiation, retries, the circuit breaker, and fault classification.
        ``read_timeout_s`` overrides the read timeout for this one request without leaking
        into other requests that share this client. Operations that need no login are sent
        without one first; see :meth:`onveef.client.OnvifClient.call`.
        """
        await self._ensure(service)
        xaddr = self.require(service)
        wants_auth = (
            self._credentials.configured and operation not in _NOAUTH_OPERATIONS
            if require_auth is None
            else require_auth
        )
        looks_at_logins = operation not in _PRE_AUTH_OPERATIONS
        if not wants_auth:
            try:
                return await self._call_raw(
                    xaddr=xaddr,
                    operation=operation,
                    body_inner=body_inner,
                    with_auth=False,
                    read_timeout_s=read_timeout_s,
                )
            except OnvifAuthError:
                if not self._credentials.configured:
                    raise
                looks_at_logins = True
        return await self._with_auth_recovery(
            lambda password_text: self._call_raw(
                xaddr=xaddr,
                operation=operation,
                body_inner=body_inner,
                with_auth=True,
                password_text=password_text,
                read_timeout_s=read_timeout_s,
            ),
            operation=operation,
            url=xaddr,
            proves_login=looks_at_logins,
        )

    async def _with_auth_recovery(
        self,
        send: Callable[[bool | None], Awaitable[str]],
        *,
        operation: str,
        url: str,
        proves_login: bool = True,
    ) -> str:
        """Run an authenticated ``send``, spending as few refused logins as possible.

        See :meth:`onveef.transport.SyncTransport._with_auth_recovery`.
        """
        if not self._credentials.configured:
            return await send(None)
        self._follow_credentials()
        if self._refused_at is not None:
            age = time.monotonic() - self._refused_at
            if age < self._auth_refusal_cooldown_s:
                raise _held_login_error(operation, age)
        await self._read_clock_first(url)
        used_offset, used_text = self._clock_offset_s, self._password_text
        try:
            text = await send(None)
        except OnvifAuthError as refusal:
            text = await self._retry_refused_login(
                send, refusal, used_offset, used_text, operation=operation, url=url
            )
        if proves_login:
            self._refused_at = None
            self._login_proven = True
            self._clock_due = float("inf")
        return text

    def _follow_credentials(self) -> None:
        """Forget what is known about a login once the caller has changed it in place."""
        login = (self._credentials.username, self._credentials.password)
        if login != self._login:
            self._login = login
            self._sticky_http_auth = None
            self._refused_at = None
            self._login_proven = False

    async def _retry_refused_login(
        self,
        send: Callable[[bool | None], Awaitable[str]],
        refusal: OnvifAuthError,
        used_offset: float,
        used_text: bool,
        *,
        operation: str,
        url: str,
    ) -> str:
        """Send a refused request again where that can help, else raise what the refusal means.

        See :meth:`onveef.transport.SyncTransport._retry_refused_login`.
        """
        if await self._resync_clock(used_offset) or self._password_text != used_text:
            try:
                return await send(None)
            except OnvifAuthError as again:
                refusal = again
        if self._password_text_fallback and not (self._password_text or self._login_proven):
            logger.warning(
                "onveef: digest auth failed for '%s'; retrying with plaintext PasswordText%s",
                operation,
                " over an unencrypted http:// connection" if url.startswith("http://") else "",
            )
            try:
                text = await send(True)
            except OnvifAuthError as again:
                refusal = again
            else:
                self._password_text = True
                logger.warning(
                    "onveef: %s accepted PasswordText; this client uses it from now on",
                    self._endpoint.device_xaddr,
                )
                return text
        if self._login_proven:
            raise OnvifPermissionError(
                f"ONVIF call '{operation}' is not permitted for this account: {refusal}"
            ) from refusal
        self._refused_at = time.monotonic()
        raise refusal

    async def _read_clock_first(self, url: str) -> None:
        """Read the device clock ahead of the first login, so its stamp is not refused.

        See :meth:`onveef.transport.SyncTransport._read_clock_first`.
        """
        if time.monotonic() < self._clock_due or not self.local_address():
            return
        offset = None
        seen = self._clock_attempts
        async with self._clock_lock:
            if self._clock_attempts == seen and time.monotonic() >= self._clock_due:
                error: OnvifError | None = None
                try:
                    offset = await self._measure_clock()
                except OnvifError as exc:
                    error = exc
                if isinstance(error, (OnvifTransportError, OnvifServiceUnavailableError)):
                    self._clock_checked_at = float("-inf")
                    nobody = _hopeless(error, url, self._endpoint.device_xaddr) and error.stage
                    if not nobody:
                        self._clock_due = time.monotonic() + _CLOCK_RESYNC_INTERVAL_S
                else:
                    self._clock_due = float("inf")
                self._clock_error = error
                self._clock_attempts += 1
            failed = self._clock_error if self._clock_attempts != seen else None
        if failed is not None and _hopeless(failed, url, self._endpoint.device_xaddr):
            raise failed
        if offset is not None and self._on_clock_resync is not None:
            self._on_clock_resync(offset)

    async def _measure_clock(self) -> float | None:
        """Read the device clock and sign on it from now on; ``None`` if the reply has no time.

        See :meth:`onveef.transport.SyncTransport._measure_clock`.
        """
        self._clock_checked_at = time.monotonic()
        xml = await self._call_raw(
            xaddr=self._endpoint.url("device"),
            operation="GetSystemDateAndTime",
            body_inner=envelopes.device_get_system_date_time(),
            with_auth=False,
            retry_timeouts=False,
        )
        device_utc = _device_utc(parsers.parse_system_datetime(xml))
        if device_utc is None:
            return None
        offset = (device_utc - datetime.now(UTC)).total_seconds()
        self._clock_offset_s = offset
        logger.debug("onveef: %s clock offset is %.1fs", self._endpoint.device_xaddr, offset)
        return offset

    async def _resync_clock(self, used_offset: float) -> bool:
        """Re-measure the device clock after a refused login; ``True`` when a retry is worth it.

        See :meth:`onveef.transport.SyncTransport._resync_clock`.
        """
        async with self._clock_lock:
            if abs(self._clock_offset_s - used_offset) >= _CLOCK_RESYNC_MIN_S:
                return True
            if time.monotonic() - self._clock_checked_at < _CLOCK_RESYNC_INTERVAL_S:
                return False
            try:
                offset = await self._measure_clock()
            except OnvifError:
                return False
        if offset is None:
            return False
        if self._on_clock_resync is not None:
            self._on_clock_resync(offset)
        return abs(offset - used_offset) >= _CLOCK_RESYNC_MIN_S

    def _use_password(self, password: str) -> None:
        """Authenticate with ``password`` from now on (after changing it on the device)."""
        self._credentials = OnvifCredentials(self._credentials.username, password)
        self._login = (self._credentials.username, password)
        self._sticky_http_auth = None
        self._refused_at = None

    def _long_poll_timeout(self, held_s: float) -> float:
        """The read timeout for a request the device may legitimately hold for ``held_s``."""
        read = self._timeout.read
        return max(read if read is not None else 0.0, held_s + _LONG_POLL_GRACE_S)

    async def _post_xml(
        self,
        *,
        url: str,
        envelope: str,
        operation: str,
        read_timeout_s: float | None = None,
        bare: str | None = None,
    ) -> str:
        if self._breaker_open():
            raise OnvifTransportError(
                f"ONVIF call '{operation}' skipped: device circuit breaker open "
                "(recent transport failures)."
            )
        return await self._send_cycle(
            xaddr=url,
            operation=operation,
            envelope=envelope,
            read_timeout_s=read_timeout_s,
            bare=bare,
        )

    async def _post_subscription(
        self,
        *,
        subscription_url: str,
        body: str,
        wsa_action: str,
        operation: str,
        read_timeout_s: float | None = None,
    ) -> str:
        async def send(password_text: bool | None) -> str:
            envelope = envelopes.build_envelope(
                body,
                username=self._credentials.username,
                password=self._credentials.password,
                wsa_action=wsa_action,
                wsa_to=subscription_url,
                clock_offset_s=self._clock_offset_s,
                use_password_text=self._password_text if password_text is None else password_text,
                add_timestamp=self._ws_timestamp,
            )
            return await self._post_xml(
                url=subscription_url,
                envelope=envelope,
                operation=operation,
                read_timeout_s=read_timeout_s,
                bare=self._http_auth_envelope(
                    envelope, body, wsa_action=wsa_action, wsa_to=subscription_url
                ),
            )

        return await self._with_auth_recovery(send, operation=operation, url=subscription_url)
