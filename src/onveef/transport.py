"""Shared connection objects and the synchronous transport core.

Everything here is about *reaching* a device — endpoints, credentials, auth,
retries, the circuit breaker and fault classification. The ONVIF operations
themselves live in :mod:`onveef.ops` and are mixed in by
:class:`~onveef.client.OnvifClient`.
"""

from __future__ import annotations

import logging
import random
import re
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from types import TracebackType
from typing import Any, TypeVar
from urllib.parse import urlsplit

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

logger = logging.getLogger("onveef")

UTC = timezone.utc  # the object datetime.UTC names on Python 3.11+
_SyncT = TypeVar("_SyncT", bound="SyncTransport")  # typing.Self is Python 3.11+
_ErrorT = TypeVar("_ErrorT", bound=OnvifError)


def _package_version() -> str:
    """Return the installed package version, or ``0`` when running from a bare checkout."""
    try:
        return metadata.version("onveef")
    except metadata.PackageNotFoundError:
        return "0"


DEFAULT_TIMEOUT_S = 5.0
DEFAULT_USER_AGENT = f"onveef/{_package_version()}"
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_RESPONSE_BYTES = DEFAULT_MAX_RESPONSE_BYTES
_DEFAULT_DEVICE_PATH = "/onvif/device_service"
_CONTENT_TYPES = (
    "application/soap+xml; charset=utf-8",
    "text/xml; charset=utf-8",
)
_NOAUTH_OPERATIONS = frozenset({"GetSystemDateAndTime", "GetCapabilities", "GetServices"})
"""Sent without a login first: the client itself needs them before it can log in."""
_PRE_AUTH_OPERATIONS = _NOAUTH_OPERATIONS | {
    "GetHostname",
    "GetServiceCapabilities",
    "GetWsdlUrl",
    "GetEndpointReference",
}
"""Everything the specification has devices answer to anyone, a wrong password included."""
_ISO8601_DURATION = re.compile(r"^-?P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$")
AUTH_REFUSAL_COOLDOWN_S = 300.0
"""How long a login the device refused is held back: vendors lock accounts after a few."""
_CLOCK_RESYNC_MIN_S = 2.0
"""A re-measured device clock that moved less than this does not justify a second login."""
_CLOCK_RESYNC_INTERVAL_S = 60.0
"""How often a long-lived client may re-measure the device clock after a refused login."""
_LONG_POLL_GRACE_S = 5.0
"""Read-timeout headroom over the time a device may legitimately hold a long poll."""
ClockResyncCallback = Callable[[float], None]


def _device_utc(info: dict[str, Any]) -> datetime | None:
    """The device's UTC clock from a :func:`~onveef.parsers.parse_system_datetime` dict."""
    utc = info.get("UTCDateTime")
    if not isinstance(utc, dict):
        return None
    try:
        return datetime(
            utc["year"],
            utc["month"],
            utc["day"],
            utc["hour"],
            utc["minute"],
            utc["second"],
            tzinfo=UTC,
        )
    except (KeyError, ValueError, TypeError):
        return None


def _staged(error: _ErrorT, stage: str) -> _ErrorT:
    """Tag ``error`` with how far its request got (:attr:`OnvifError.stage`)."""
    error.stage = stage
    return error


def _connect_error(
    exc: httpx2.ConnectTimeout | httpx2.ConnectError, operation: str, *, answered: bool
) -> OnvifTransportError:
    """Classify a connection that was never opened.

    Final for a device that has not answered this client yet, since waiting out the same
    timeout again tells nothing new. One that has answered is only busy, and worth a retry.
    """
    kind = OnvifTimeoutError if isinstance(exc, httpx2.ConnectTimeout) else OnvifTransportError
    error = kind(f"ONVIF call '{operation}' could not connect: {exc}", retryable=answered)
    return _staged(error, "busy" if answered else "connect")


def _speaks_onvif(status: int, text: str, operation: str, *, answered: bool) -> bool:
    """Whether a reply without a fault can come from an ONVIF service.

    Any web server may answer ``200`` with a page, so a body has to be XML, or a MIME message
    around it. No body at all is accepted where firmware does that: after a write, and from a
    device that has already answered this client in XML.
    """
    body = text.lstrip("\ufeff \t\r\n")
    if not body:
        return status < 300 and (answered or not _is_idempotent(operation))
    head = body[:512].lower()
    if head.startswith("--"):
        return True
    return head.startswith("<") and "<html" not in head and "<!doctype html" not in head


def _not_onvif_error(operation: str, status: int) -> OnvifTransportError:
    return _staged(
        OnvifTransportError(
            f"ONVIF call '{operation}' was answered (HTTP {status}), but not in ONVIF's XML: "
            "this address is not an ONVIF service."
        ),
        "not_onvif",
    )


def _unreachable(exc: OnvifError) -> bool:
    """Whether ``exc`` means the device could not be asked at all, as opposed to saying no."""
    return isinstance(exc, OnvifTimeoutError) or exc.stage == "connect"


def _hopeless(error: OnvifError, url: str, device_url: str) -> bool:
    """Whether a request to ``url`` would fail too once reading the device clock gave ``error``.

    So when nothing answers at the address both share, or when the very URL turned out not to be
    an ONVIF service. Services may live elsewhere than the device service, so anything else is
    no verdict on them.
    """
    if error.stage == "connect" or (isinstance(error, OnvifTimeoutError) and not error.stage):
        return urlsplit(url).netloc == urlsplit(device_url).netloc
    return error.stage == "not_onvif" and url == device_url


def _held_login_error(operation: str, age_s: float) -> OnvifAuthError:
    return _staged(
        OnvifAuthError(
            f"ONVIF call '{operation}' not sent: the device refused this login {age_s:.0f}s "
            "ago, and repeating it could lock the account."
        ),
        "held",
    )


def _fault_error(operation: str, xml: str, *, login_proven: bool = False) -> OnvifError:
    """Classify a SOAP fault: rejected credentials, an unimplemented operation, or other."""
    fault = parsers.parse_fault(xml)
    if parsers.fault_is_auth(xml, operation, login_proven=login_proven):
        return OnvifAuthError(f"ONVIF call '{operation}' denied: {fault}")
    if parsers.fault_is_unsupported(fault):
        return OnvifOperationNotSupportedError(
            f"ONVIF call '{operation}' is not supported by this device."
        )
    return OnvifFaultError(f"ONVIF call '{operation}' fault: {fault}")


def _iso8601_seconds(value: str, default: float) -> float:
    """Convert an ISO-8601 duration like ``PT30S`` to seconds; ``default`` if unparseable."""
    match = _ISO8601_DURATION.match(value.strip()) if value else None
    if match is None:
        return default
    days, hours, minutes, seconds = match.groups()
    total = (
        int(days or 0) * 86400
        + int(hours or 0) * 3600
        + int(minutes or 0) * 60
        + float(seconds or 0)
    )
    return total or default


def _is_idempotent(operation: str) -> bool:
    """Whether an operation is safe to retry automatically (reads, not state changes)."""
    return operation.startswith(("Get", "Find", "Pull")) or operation in _NOAUTH_OPERATIONS


@dataclass(slots=True)
class OnvifCredentials:
    """ONVIF account credentials. The password is hidden from ``repr()`` to avoid leaks."""

    username: str = ""
    password: str = field(default="", repr=False)

    @property
    def configured(self) -> bool:
        """``True`` when a username is set (i.e. authenticated calls should be attempted)."""
        return bool(self.username)


@dataclass(slots=True)
class OnvifEndpoint:
    """The device's base URL plus the per-service XAddr map discovered from it."""

    device_xaddr: str
    services: dict[str, str] = field(default_factory=dict)

    @classmethod
    def for_host(
        cls,
        host: str,
        *,
        port: int = 80,
        use_https: bool = False,
        device_path: str = _DEFAULT_DEVICE_PATH,
    ) -> OnvifEndpoint:
        """Build an endpoint for ``host``/``port``, deriving the device-service URL.

        Bare hosts, ``host:port`` strings, and full ``http(s)://`` URLs are all accepted.
        """
        if "://" in host:
            device_xaddr = host
        else:
            scheme = "https" if use_https else "http"
            netloc = host if ":" in host else f"{host}:{port}"
            device_xaddr = f"{scheme}://{netloc}{device_path}"
        return cls(device_xaddr=device_xaddr)

    def url(self, key: str) -> str:
        """Return the XAddr for a service key (``""`` if not advertised)."""
        if key == "device":
            return self.services.get("device") or self.device_xaddr
        return self.services.get(key, "")

    def has(self, key: str) -> bool:
        """Whether the device advertises the given service key."""
        return bool(self.services.get(key))


@dataclass(slots=True)
class OnvifCallResult:
    xml: str
    operation: str
    xaddr: str


class SyncTransport:
    """The transport half of :class:`~onveef.client.OnvifClient`.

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
        transport: httpx2.BaseTransport | None = None,
        proxy: str | None = None,
        http_client: httpx2.Client | None = None,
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
        self._discover_lock = threading.RLock()
        self._clock_lock = threading.Lock()
        self._owns_client = http_client is None
        self._client = http_client or httpx2.Client(
            timeout=self._timeout,
            verify=verify_tls,
            headers={"User-Agent": user_agent},
            follow_redirects=False,
            transport=transport,
            proxy=proxy,
        )

    def __enter__(self: _SyncT) -> _SyncT:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP connection pool, unless it was supplied by the caller."""
        if self._owns_client:
            self._client.close()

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

        Measured with an unauthenticated ``GetSystemDateAndTime`` when the client discovers
        the device's services and again after a refused login, and used to stamp every
        WS-Security header after that. Keep it (or receive it through ``on_clock_resync``)
        and pass it as ``clock_offset_s=`` to the next client for the same device, so that
        client signs on the right clock without asking.
        """
        return self._clock_offset_s

    @property
    def login_proven(self) -> bool:
        """Whether the device has accepted a request signed by this client.

        From then on a refusal means the account lacks the rights
        (:class:`~onveef.exceptions.OnvifPermissionError`), not that the password is wrong.
        """
        return self._login_proven

    def connect(self: _SyncT) -> _SyncT:
        """Eagerly discover the device's services and return ``self`` for chaining.

        Optional — services are discovered lazily on first use anyway — but handy when you
        want it to happen up front. Raises when the device cannot be reached. If it could not
        list its services for another reason, the first call that needs one says why. The login
        is not checked here: services are listed without one, so a wrong password shows on the
        first call that needs it.
        """
        self._discover_once()
        return self

    def get_capabilities(self) -> dict[str, str]:
        """Return the ONVIF ``GetCapabilities`` result from the Device service, parsed by ``parsers.parse_capabilities`` into ``dict[str, str]``."""
        xml = self.call(
            service="device",
            operation="GetCapabilities",
            body_inner=envelopes.device_get_capabilities(),
        )
        return parsers.parse_capabilities(xml)

    def get_services(self) -> dict[str, str]:
        """Return the ONVIF ``GetServices`` result from the Device service, parsed by ``parsers.parse_services`` into ``dict[str, str]``."""
        xml = self.call(
            service="device",
            operation="GetServices",
            body_inner=envelopes.device_get_services(include_capability=False),
        )
        return parsers.parse_services(xml)

    def discover_services(self) -> dict[str, str]:
        """Return the device's service-to-XAddr map, trying ``GetServices`` first and falling back to ``GetCapabilities``.

        Unless ``rewrite_host=False`` was passed, every XAddr is re-pointed at the address
        this client reached the device on, so devices that advertise their own unreachable
        address (NAT, port forward, Docker bridge, stale DHCP lease) still work.
        """
        try:
            services = self.get_services()
            if not services:
                services = self.get_capabilities()
        except OnvifFaultError:
            services = self.get_capabilities()
        if not self._rewrite_host:
            return services
        return urls.rewrite_service_map(services, self._endpoint.device_xaddr)

    def get_system_date_time(self) -> dict[str, Any]:
        """Return the ONVIF ``GetSystemDateAndTime`` result from the Device service, parsed by ``parsers.parse_system_datetime`` into ``dict[str, Any]``.

        Sent without WS-Security first (it is a pre-authentication operation): this is the
        call that measures clock skew, and a device that checks the header's timestamp
        would refuse a request stamped on the very clock being corrected.
        """
        xml = self.call(
            service="device",
            operation="GetSystemDateAndTime",
            body_inner=envelopes.device_get_system_date_time(),
            require_auth=False,
        )
        return parsers.parse_system_datetime(xml)

    def _discover_once(self) -> None:
        """Find the device's services, once.

        Only an answer settles it: after a failure the next call asks again. Calls that were
        waiting for the attempt that failed share its outcome, rather than queueing up for a
        timeout each.
        """
        if self._discovered:
            return
        seen = self._discovery_attempts
        with self._discover_lock:
            if not self._discovered and self._discovery_attempts == seen:
                error: OnvifError | None = None
                services: dict[str, str] = {}
                try:
                    services = self.discover_services()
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

    def _has(self, service: str) -> bool:
        """Whether the device advertises ``service``, running auto-discovery first if needed."""
        if not self._endpoint.has(service) and self._auto_discover and not self._discovered:
            self._discover_once()
        return self._endpoint.has(service)

    def require(self, service: str) -> str:
        """Resolve a service key to its XAddr, discovering services first if needed.

        Raises:
            OnvifCapabilityMissingError: if the device does not advertise the service.
        """
        url = self._endpoint.url(service)
        if url:
            return url
        if service != "device" and self._auto_discover and not self._discovered:
            self._discover_once()
            url = self._endpoint.url(service)
            if url:
                return url
        raise self._missing(f"Device does not advertise the '{service}' ONVIF service.")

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

    def _raw_post(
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
        with self._client.stream(
            "POST",
            url,
            content=envelope,
            headers={"Content-Type": content_type},
            timeout=timeout,
            auth=auth,
        ) as response:
            body = bytearray()
            for chunk in response.iter_bytes():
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

    def _post_soap(
        self,
        *,
        url: str,
        envelope: str,
        content_type: str,
        read_timeout_s: float | None = None,
        bare: str | None = None,
    ) -> tuple[int, str]:
        """POST one envelope, answering an HTTP ``401`` challenge if the request may log in.

        ``bare`` is the envelope to send with HTTP auth: the same request without its
        WS-Security header, so a device never gets two logins to check, and count, in one
        request. ``None`` marks a request that must not log in at all.

        A device that accepted HTTP auth gets it up front from then on, instead of answering
        every request with a ``401`` first. Reusing one ``DigestAuth`` also keeps its
        challenge, so later requests go out already signed.
        """
        auth = None if bare is None else self._sticky_http_auth
        status, text, challenge = self._raw_post(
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
        status, text, _ = self._raw_post(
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

    def _send_cycle(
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
                status, text = self._post_soap(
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

    def _call_raw(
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
                return self._send_cycle(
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
                time.sleep(self._backoff(attempt))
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

    def call(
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
        Most callers should use the typed helper methods instead.

        ``GetSystemDateAndTime``, ``GetServices`` and ``GetCapabilities`` are answered
        without a login by the ONVIF specification, so they are sent without one first: a
        device that checks every login it is sent would count a wrong one.

        Args:
            service: Service key (``"device"``, ``"media"``, ``"ptz"``, …).
            operation: ONVIF operation name (for logging and idempotency detection).
            body_inner: The SOAP ``Body`` inner XML (see :mod:`onveef.envelopes`).
            require_auth: Force auth on/off; ``None`` decides automatically.
            read_timeout_s: Override the read timeout for this one request (used by
                long-polling operations). Retries are disabled when it is set, and the
                override never leaks into other requests sharing this client.
        """
        xaddr = self.require(service)
        wants_auth = (
            self._credentials.configured and operation not in _NOAUTH_OPERATIONS
            if require_auth is None
            else require_auth
        )
        looks_at_logins = operation not in _PRE_AUTH_OPERATIONS
        if not wants_auth:
            try:
                return self._call_raw(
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
        return self._with_auth_recovery(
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

    def _with_auth_recovery(
        self,
        send: Callable[[bool | None], str],
        *,
        operation: str,
        url: str,
        proves_login: bool = True,
    ) -> str:
        """Run an authenticated ``send``, spending as few refused logins as possible.

        ``send(password_text)`` builds and posts the request (``None`` meaning "the client's
        current password mode"). Cameras lock an account after a handful of refused logins,
        so a login that was refused and could not be recovered is not sent again for
        ``auth_refusal_cooldown_s``. A refusal after a login that worked is about the
        account's rights and holds nothing back.

        ``proves_login`` is ``False`` for an operation devices answer to anyone: that it
        worked says nothing about the password.
        """
        if not self._credentials.configured:
            return send(None)
        self._follow_credentials()
        if self._refused_at is not None:
            age = time.monotonic() - self._refused_at
            if age < self._auth_refusal_cooldown_s:
                raise _held_login_error(operation, age)
        self._read_clock_first(url)
        used_offset, used_text = self._clock_offset_s, self._password_text
        try:
            text = send(None)
        except OnvifAuthError as refusal:
            text = self._retry_refused_login(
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

    def _retry_refused_login(
        self,
        send: Callable[[bool | None], str],
        refusal: OnvifAuthError,
        used_offset: float,
        used_text: bool,
        *,
        operation: str,
        url: str,
    ) -> str:
        """Send a refused request again where that can help, else raise what the refusal means.

        It can help when the clock moved, or when another call switched this client to
        PasswordText since the request was signed. If it does not, the password is tried as
        ``PasswordText`` when opted in with ``password_text_fallback`` and while no login has
        worked yet — and kept that way for this client once it works, so the device is not
        handed a failed digest login on every later call.
        """
        if self._resync_clock(used_offset) or self._password_text != used_text:
            try:
                return send(None)
            except OnvifAuthError as again:
                refusal = again
        if self._password_text_fallback and not (self._password_text or self._login_proven):
            logger.warning(
                "onveef: digest auth failed for '%s'; retrying with plaintext PasswordText%s",
                operation,
                " over an unencrypted http:// connection" if url.startswith("http://") else "",
            )
            try:
                text = send(True)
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

    def _read_clock_first(self, url: str) -> None:
        """Read the device clock ahead of the first login, so its stamp is not refused.

        ``url`` is where the login is about to go. Not needed when the caller passed
        ``clock_offset_s``, once the device has answered, or once a login has worked. Until
        then a device that could not say is asked again before a later login, at most once per
        :data:`_CLOCK_RESYNC_INTERVAL_S`. The call ends here only when it would fail as well
        (:func:`_hopeless`), and then without a login. Calls that were waiting for the reading
        share its outcome, rather than queueing up for a timeout each.
        """
        if time.monotonic() < self._clock_due or not self.local_address():
            return
        offset = None
        seen = self._clock_attempts
        with self._clock_lock:
            if self._clock_attempts == seen and time.monotonic() >= self._clock_due:
                error: OnvifError | None = None
                try:
                    offset = self._measure_clock()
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

    def _measure_clock(self) -> float | None:
        """Read the device clock and sign on it from now on; ``None`` if the reply has no time.

        Asked without a login only: a device that wants one for this would check its stamp
        against the very clock being asked for. A timeout is not waited out twice, because the
        caller has a request of its own to send. Call it holding ``_clock_lock``.
        """
        self._clock_checked_at = time.monotonic()
        xml = self._call_raw(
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

    def _resync_clock(self, used_offset: float) -> bool:
        """Re-measure the device clock after a refused login; ``True`` when a retry is worth it.

        A retry is worth it when the offset now differs by at least
        :data:`_CLOCK_RESYNC_MIN_S` from ``used_offset``, the one the refused request was
        signed with — whether this call measured it or a concurrent call already had. The
        clock is read at most once per :data:`_CLOCK_RESYNC_INTERVAL_S`: often enough for a
        long-lived client to follow a device whose clock jumps (an NTP correction after a
        reboot), rarely enough that wrong credentials cost one extra unauthenticated request
        a minute instead of one per call.
        """
        with self._clock_lock:
            if abs(self._clock_offset_s - used_offset) >= _CLOCK_RESYNC_MIN_S:
                return True
            if time.monotonic() - self._clock_checked_at < _CLOCK_RESYNC_INTERVAL_S:
                return False
            try:
                offset = self._measure_clock()
            except OnvifError:
                return False
        if offset is None:
            return False
        if self._on_clock_resync is not None:
            self._on_clock_resync(offset)
        return abs(offset - used_offset) >= _CLOCK_RESYNC_MIN_S

    def _use_password(self, password: str) -> None:
        """Authenticate with ``password`` from now on (after changing it on the device).

        Replaces the credentials object rather than mutating it, since it may be the
        caller's, and drops what belongs to the old password: the cached HTTP auth, and the
        hold a refusal of it may have caused.
        """
        self._credentials = OnvifCredentials(self._credentials.username, password)
        self._login = (self._credentials.username, password)
        self._sticky_http_auth = None
        self._refused_at = None

    def _long_poll_timeout(self, held_s: float) -> float:
        """The read timeout for a request the device may legitimately hold for ``held_s``."""
        read = self._timeout.read
        return max(read if read is not None else 0.0, held_s + _LONG_POLL_GRACE_S)

    def _media_service(self) -> tuple[str, bool]:
        if self._has("media"):
            return "media", False
        if self._endpoint.has("media2"):
            return "media2", True
        raise self._missing("Device does not advertise a Media service.")

    def _relay_service(self) -> tuple[str, bool]:
        if self._has("deviceio"):
            return "deviceio", True
        return "device", False

    def _post_subscription(
        self,
        *,
        subscription_url: str,
        body: str,
        wsa_action: str,
        operation: str,
        read_timeout_s: float | None = None,
    ) -> str:
        def send(password_text: bool | None) -> str:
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
            return self._post_xml(
                url=subscription_url,
                envelope=envelope,
                operation=operation,
                read_timeout_s=read_timeout_s,
                bare=self._http_auth_envelope(
                    envelope, body, wsa_action=wsa_action, wsa_to=subscription_url
                ),
            )

        return self._with_auth_recovery(send, operation=operation, url=subscription_url)

    def _post_xml(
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
        return self._send_cycle(
            xaddr=url,
            operation=operation,
            envelope=envelope,
            read_timeout_s=read_timeout_s,
            bare=bare,
        )

    def _require_media1(self, operation: str) -> None:
        if not self._has("media"):
            raise self._missing(f"{operation} requires the legacy Media service.")


def _snapshot_get(
    *,
    snapshot_uri: str,
    auth: httpx2.Auth | None,
    timeout_s: float,
    verify_tls: bool | str | ssl.SSLContext,
) -> tuple[int, bytes, str]:
    """GET a snapshot: status, picture and its content type, or the challenge of a refusal."""
    try:
        with (
            httpx2.Client(
                timeout=timeout_s, verify=verify_tls, auth=auth, follow_redirects=False
            ) as client,
            client.stream(
                "GET", snapshot_uri, headers={"User-Agent": DEFAULT_USER_AGENT}
            ) as response,
        ):
            if response.status_code >= 400:
                return response.status_code, b"", response.headers.get("WWW-Authenticate", "")
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise OnvifTransportError(
                        f"Snapshot exceeded the {_MAX_RESPONSE_BYTES}-byte cap."
                    )
            return (
                response.status_code,
                bytes(body),
                response.headers.get("Content-Type", "image/jpeg"),
            )
    except httpx2.HTTPError as exc:
        raise OnvifTransportError(f"Snapshot fetch failed: {exc}") from exc


def fetch_snapshot_bytes(
    *,
    snapshot_uri: str,
    credentials: OnvifCredentials,
    timeout_s: float = 8.0,
    verify_tls: bool | str | ssl.SSLContext = True,
) -> tuple[bytes, str]:
    """Fetch a JPEG snapshot from a snapshot URI using HTTP Digest (then Basic) auth.

    Basic follows only when the device offers it, or refuses without saying what it wants.
    Anywhere else it would be the same wrong password once more, in readable form.

    Args:
        snapshot_uri: The URI returned by ``GetSnapshotUri``.
        credentials: Account used for HTTP auth (anonymous if not configured).
        timeout_s: Per-request timeout.
        verify_tls: Verify TLS certs (default ``True``; pass ``False`` for self-signed).

    Returns:
        ``(image_bytes, content_type)``.
    """
    if not snapshot_uri:
        raise OnvifCapabilityMissingError("Snapshot URI is not available.")
    auth: httpx2.Auth | None = (
        httpx2.DigestAuth(credentials.username, credentials.password)
        if credentials.configured
        else None
    )
    status, body, content_type = _snapshot_get(
        snapshot_uri=snapshot_uri, auth=auth, timeout_s=timeout_s, verify_tls=verify_tls
    )
    challenge = content_type.lower() if status == 401 else ""
    if status == 401 and credentials.configured and ("basic" in challenge or not challenge):
        status, body, content_type = _snapshot_get(
            snapshot_uri=snapshot_uri,
            auth=httpx2.BasicAuth(credentials.username, credentials.password),
            timeout_s=timeout_s,
            verify_tls=verify_tls,
        )
    if status == 401:
        raise OnvifAuthError("Snapshot request was unauthorized.")
    if status >= 400:
        raise OnvifTransportError(f"Snapshot returned HTTP {status}.")
    return body, content_type
