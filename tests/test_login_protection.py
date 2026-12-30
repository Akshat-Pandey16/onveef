"""Never spend a refused login that can be avoided: cameras lock an account after a few.

Every test runs against both clients through the ``connect`` fixture, so the asyncio client
cannot fall behind the synchronous one.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Iterator
from typing import Any

import httpx2
import pytest

from fakecamera import DEVICE, ENVELOPE, NOT_AUTHORIZED, PASSWORD, FakeCamera
from onveef import envelopes, parsers, transport
from onveef.aclient import AsyncOnvifClient
from onveef.client import OnvifClient, OnvifCredentials, OnvifEndpoint
from onveef.exceptions import (
    OnvifAuthError,
    OnvifCapabilityMissingError,
    OnvifFaultError,
    OnvifPermissionError,
    OnvifServiceUnavailableError,
    OnvifTimeoutError,
    OnvifTransportError,
)

Handler = Callable[[httpx2.Request], httpx2.Response]
Connect = Callable[..., Any]
_SUBSCRIPTION = "http://cam/onvif/subscription"


class _Blocking:
    """Runs an ``AsyncOnvifClient`` from ordinary test code, call by call."""

    def __init__(self, client: AsyncOnvifClient) -> None:
        self.client = client
        self._loop = asyncio.new_event_loop()

    def __getattr__(self, name: str) -> Any:
        member = getattr(self.client, name)
        if not inspect.iscoroutinefunction(member):
            return member
        return lambda *args, **kwargs: self.run(member(*args, **kwargs))

    def run(self, awaitable: Any) -> Any:
        return self._loop.run_until_complete(awaitable)

    def close(self) -> None:
        self._loop.run_until_complete(self.client.aclose())
        self._loop.close()


def _inner(client: Any) -> Any:
    """The client itself, for tests that reach into its state."""
    return client.client if isinstance(client, _Blocking) else client


@pytest.fixture(params=["sync", "async"])
def connect(request: pytest.FixtureRequest) -> Iterator[Connect]:
    """Build a client of either kind for a camera, or for any request handler."""
    opened: list[Any] = []

    def build(
        camera: FakeCamera | Handler, *, discover: bool = False, device: str = DEVICE, **kwargs: Any
    ) -> Any:
        handler = camera.handler if isinstance(camera, FakeCamera) else camera
        kwargs.setdefault("credentials", OnvifCredentials("admin", PASSWORD))
        kwargs["transport"] = httpx2.MockTransport(handler)
        if discover:
            kwargs["host"] = DEVICE
        else:
            services = {"device": device, "media": "http://cam/onvif/media"}
            services |= kwargs.pop("services", {})
            kwargs["endpoint"] = OnvifEndpoint(device_xaddr=device, services=services)
        client: Any = (
            OnvifClient(**kwargs)
            if request.param == "sync"
            else _Blocking(AsyncOnvifClient(**kwargs))
        )
        _inner(client)._backoff = lambda attempt: 0.0
        opened.append(client)
        return client

    yield build
    for client in opened:
        client.close()


# -- a refused login is held back ---------------------------------------------------------


def test_a_refused_login_is_not_sent_again(connect: Connect) -> None:
    camera = FakeCamera(password="different")
    client = connect(camera)
    with pytest.raises(OnvifAuthError) as first:
        client.get_device_information()
    assert first.value.stage == ""
    asked = len(camera.requests)
    for call in (client.get_device_information, client.get_profiles, client.get_users):
        with pytest.raises(OnvifAuthError, match="not sent") as later:
            call()
        assert later.value.stage == "held"
    assert len(camera.requests) == asked
    assert camera.refused == 1


def test_a_held_login_is_tried_again_when_the_time_is_up(connect: Connect) -> None:
    camera = FakeCamera(password="different")
    client = connect(camera, auth_refusal_cooldown_s=60)
    with pytest.raises(OnvifAuthError):
        client.get_device_information()
    camera.password = PASSWORD
    with pytest.raises(OnvifAuthError, match="not sent"):
        client.get_device_information()
    _inner(client)._refused_at -= 61
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert client.login_proven


def test_holding_a_refused_login_can_be_turned_off(connect: Connect) -> None:
    camera = FakeCamera(password="different")
    client = connect(camera, auth_refusal_cooldown_s=0)
    for _ in range(3):
        with pytest.raises(OnvifAuthError):
            client.get_device_information()
    assert camera.refused == 3


def test_the_hold_covers_subscription_requests(connect: Connect) -> None:
    camera = FakeCamera(password="different")
    client = connect(camera)
    with pytest.raises(OnvifAuthError):
        client.events_pull_messages(subscription_url=_SUBSCRIPTION)
    with pytest.raises(OnvifAuthError, match="not sent"):
        client.events_pull_messages(subscription_url=_SUBSCRIPTION)
    with pytest.raises(OnvifAuthError, match="not sent"):
        client.get_profiles()
    assert camera.refused == 1


def test_operations_that_need_no_login_still_work_while_it_is_held(connect: Connect) -> None:
    camera = FakeCamera(password="different")
    client = connect(camera)
    with pytest.raises(OnvifAuthError):
        client.get_device_information()
    assert client.get_system_date_time()["UTCDateTime"]["year"] >= 2026
    assert client.get_services() == {"media": "http://cam/onvif/media"}
    assert camera.logins[-2:] == ["", ""]


def test_a_new_password_lifts_the_hold(connect: Connect) -> None:
    camera = FakeCamera(password="new")
    client = connect(camera)
    with pytest.raises(OnvifAuthError):
        client.get_device_information()
    _inner(client)._use_password("new")
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"


def test_a_client_without_credentials_is_never_held_nor_proven(connect: Connect) -> None:
    camera = FakeCamera()
    client = connect(camera, credentials=OnvifCredentials())
    for _ in range(2):
        with pytest.raises(OnvifAuthError) as refused:
            client.get_device_information()
        assert refused.value.stage == ""
    client.get_services()
    assert not client.login_proven
    assert camera.logins == ["", "", ""]


@pytest.mark.parametrize("digest_only", [False, True])
def test_a_password_corrected_in_place_lifts_the_hold(connect: Connect, digest_only: bool) -> None:
    camera = FakeCamera(digest_only=digest_only)
    credentials = OnvifCredentials("admin", "typo")
    client = connect(camera, credentials=credentials)
    with pytest.raises(OnvifAuthError):
        client.get_device_information()
    credentials.password = PASSWORD
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    credentials.password = "typo again"
    refused = camera.refused
    with pytest.raises(OnvifAuthError) as failure:
        client.get_device_information()
    assert not isinstance(failure.value, OnvifPermissionError)
    with pytest.raises(OnvifAuthError, match="not sent"):
        client.get_device_information()
    assert camera.refused <= refused + (2 if digest_only else 1)


def test_a_subscription_ended_by_a_refusal_is_left_to_expire(connect: Connect) -> None:
    """Unsubscribing would send the refused login once more."""
    camera = FakeCamera()

    def handler(request: httpx2.Request) -> httpx2.Response:
        reply = camera.handler(request)
        if FakeCamera.operation(request) == "CreatePullPointSubscription":
            return FakeCamera.soap(
                f"<R><SubscriptionReference><Address>{_SUBSCRIPTION}</Address>"
                "</SubscriptionReference></R>"
            )
        return reply

    client = connect(handler, services={"events": "http://cam/onvif/events"})
    poll = _poll_async if isinstance(client, _Blocking) else _poll_sync
    poll(client, lambda: setattr(camera, "password", "changed on the camera"))
    polls = ["CreatePullPointSubscription"] + ["PullMessages"] * 3
    assert camera.operations() == ["GetSystemDateAndTime", *polls]
    assert camera.refused == 2


def _poll_sync(client: Any, change: Callable[[], None]) -> None:
    with pytest.raises(OnvifPermissionError), client.pull_point() as subscription:
        subscription.pull()
        change()
        with pytest.raises(OnvifPermissionError):
            subscription.pull()
        subscription.pull()


def _poll_async(client: Any, change: Callable[[], None]) -> None:
    async def poll() -> None:
        async with client.client.pull_point() as subscription:
            await subscription.pull()
            change()
            with pytest.raises(OnvifPermissionError):
                await subscription.pull()
            await subscription.pull()

    with pytest.raises(OnvifPermissionError):
        client.run(poll())


# -- a wrong password is not the same as too few rights -----------------------------------


def test_a_refusal_after_a_working_login_is_about_rights(connect: Connect) -> None:
    camera = FakeCamera(denied=["GetUsers"])
    client = connect(camera)
    assert not client.login_proven
    client.get_device_information()
    assert client.login_proven
    for _ in range(2):
        with pytest.raises(OnvifPermissionError, match="'GetUsers' is not permitted"):
            client.get_users()
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert camera.refused == 0


@pytest.mark.parametrize("operation", ["get_hostname", "get_endpoint_reference"])
def test_an_answer_anyone_gets_proves_no_password(connect: Connect, operation: str) -> None:
    camera = FakeCamera(password="different", open_to_all=["GetHostname", "GetEndpointReference"])
    client = connect(camera)
    getattr(client, operation)()
    assert not client.login_proven
    for _ in range(4):
        with pytest.raises(OnvifAuthError) as failure:
            client.get_profiles()
        assert not isinstance(failure.value, OnvifPermissionError)
    assert camera.refused == 1


def test_a_permission_error_is_still_an_auth_error() -> None:
    assert issubclass(OnvifPermissionError, OnvifAuthError)
    assert (OnvifPermissionError.status_code, OnvifPermissionError.code) == (403, "onvif_forbidden")


def test_plaintext_is_not_tried_for_missing_rights(connect: Connect) -> None:
    """The digest login works, so the password's form cannot be what the device objects to."""
    camera = FakeCamera(denied=["GetUsers"])
    client = connect(camera, password_text_fallback=True)
    client.get_device_information()
    with pytest.raises(OnvifPermissionError):
        client.get_users()
    assert not any("#PasswordText" in r.content.decode() for r in camera.requests)


def test_a_clock_that_jumps_is_not_taken_for_missing_rights(connect: Connect) -> None:
    camera = FakeCamera()
    client = connect(camera)
    client.get_device_information()
    camera.ahead_s = 600
    _inner(client)._clock_checked_at -= 120  # the last clock read was over a minute ago
    for _ in range(5):
        assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert camera.refused == 1


# -- the first login is right the first time ----------------------------------------------


@pytest.mark.parametrize("ahead_s", [0, 3600, -7 * 86400])
def test_the_clock_is_read_before_the_first_login(connect: Connect, ahead_s: float) -> None:
    camera = FakeCamera(ahead_s=ahead_s)
    measured: list[float] = []
    client = connect(camera, discover=True, on_clock_resync=measured.append)
    assert client.get_profiles()[0]["token"] == "P0"
    assert camera.operations() == ["GetServices", "GetSystemDateAndTime", "GetProfiles"]
    assert camera.logins == ["", "", "ws"]
    assert camera.refused == 0
    assert measured == [pytest.approx(ahead_s, abs=2)]


@pytest.mark.parametrize("discover", [True, False])
def test_that_holds_for_a_first_call_without_discovery_too(
    connect: Connect, discover: bool
) -> None:
    """The device service needs no discovery, so discovery is not the place to read the clock."""
    camera = FakeCamera(ahead_s=3600)
    client = connect(camera, discover=discover)
    for _ in range(3):
        assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert camera.operations() == ["GetSystemDateAndTime"] + ["GetDeviceInformation"] * 3
    assert camera.refused == 0


def test_the_clock_question_never_stands_in_the_way(connect: Connect) -> None:
    """Services may be reachable where the device service is not."""
    camera = FakeCamera()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "elsewhere":
            raise httpx2.ConnectError("no route", request=request)
        return camera.handler(request)

    for device in ("http://elsewhere/onvif/device_service", "http://", ""):
        client = connect(handler, device=device)
        assert [client.get_profiles()[0]["token"] for _ in range(2)] == ["P0", "P0"]


def _hanging(camera: FakeCamera, asked: list[str], *operations: str) -> Handler:
    """The camera, except that it never answers ``operations`` (anything when none are given)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        asked.append(FakeCamera.operation(request))
        if not operations or asked[-1] in operations:
            raise httpx2.ReadTimeout("no answer", request=request)
        return camera.handler(request)

    return handler


def test_a_silent_device_costs_the_first_call_one_timeout(connect: Connect) -> None:
    """Not one for the clock and then more for the call itself."""
    asked: list[str] = []
    client = connect(_hanging(FakeCamera(), asked), retries=2)
    with pytest.raises(OnvifTimeoutError):
        client.set_hostname("cam-1")
    assert asked == ["GetSystemDateAndTime"]
    with pytest.raises(OnvifTimeoutError):
        client.set_hostname("cam-1")
    assert asked == ["GetSystemDateAndTime", "SetHostname"]


def test_a_device_that_only_keeps_its_time_to_itself_still_works(connect: Connect) -> None:
    asked: list[str] = []
    client = connect(_hanging(FakeCamera(), asked, "GetSystemDateAndTime"))
    with pytest.raises(OnvifTimeoutError):
        client.get_device_information()
    client.get_device_information()
    _inner(client)._clock_checked_at = float("-inf")
    client.get_device_information()
    assert asked == ["GetSystemDateAndTime", "GetDeviceInformation", "GetDeviceInformation"]


def test_a_device_too_busy_for_its_time_is_asked_again_later(connect: Connect) -> None:
    camera = FakeCamera(ahead_s=3600, open_to_all=["GetHostname"])
    busy = [True]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if busy[0] and FakeCamera.operation(request) == "GetSystemDateAndTime":
            return httpx2.Response(503)
        return camera.handler(request)

    client = connect(handler, retries=0)
    client.get_hostname()
    busy[0] = False
    _inner(client)._clock_due -= 61
    client.get_device_information()
    assert camera.operations() == ["GetHostname", "GetSystemDateAndTime", "GetDeviceInformation"]
    assert camera.refused == 0


def test_nothing_that_is_not_onvif_gets_a_login(connect: Connect) -> None:
    sent: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.content.decode())
        return httpx2.Response(200, text="<html><body>Router login</body></html>")

    client = connect(handler, discover=True)
    for call in (client.get_device_information, client.get_device_information, client.get_users):
        with pytest.raises(OnvifTransportError) as failure:
            call()
        assert failure.value.stage == "not_onvif"
    assert not any("UsernameToken" in body for body in sent)


def test_a_known_clock_is_not_read_again(connect: Connect) -> None:
    camera = FakeCamera(ahead_s=60)
    client = connect(camera, discover=True, clock_offset_s=60)
    client.get_profiles()
    assert camera.operations() == ["GetServices", "GetProfiles"]
    assert camera.refused == 0


def test_an_anonymous_client_does_not_read_the_clock(connect: Connect) -> None:
    camera = FakeCamera()
    connect(camera, discover=True, credentials=OnvifCredentials()).connect()
    assert camera.operations() == ["GetServices"]


def test_a_device_that_will_not_tell_its_time_is_still_discovered(connect: Connect) -> None:
    camera = FakeCamera()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if FakeCamera.operation(request) == "GetSystemDateAndTime":
            return httpx2.Response(500, text="broken")
        return camera.handler(request)

    client = connect(handler, discover=True)
    assert client.connect().endpoint.has("media")
    assert client.get_profiles()[0]["token"] == "P0"


def test_a_device_that_wants_a_login_for_everything_gets_one(connect: Connect) -> None:
    camera = FakeCamera(open_reads=False)
    client = connect(camera, discover=True)
    assert client.get_profiles()[0]["token"] == "P0"
    assert camera.logins == ["", "", "ws", "ws"]
    assert camera.refused == 0


def test_the_clock_is_never_asked_with_a_login(connect: Connect) -> None:
    """A device that wants one would check its stamp against the very clock being asked for."""
    camera = FakeCamera(open_reads=False)
    client = connect(camera)
    client.get_device_information()
    camera.ahead_s = 600
    _inner(client)._clock_checked_at -= 120
    with pytest.raises(OnvifPermissionError):
        client.get_device_information()
    clock = [i for i, name in enumerate(camera.operations()) if name == "GetSystemDateAndTime"]
    assert [camera.logins[i] for i in clock] == ["", ""]
    assert camera.refused == 1


def test_a_wrong_password_there_is_still_sent_only_once(connect: Connect) -> None:
    camera = FakeCamera(open_reads=False, password="different")
    client = connect(camera, discover=True)
    client.connect()
    with pytest.raises(OnvifAuthError):
        client.get_device_information()
    assert camera.refused == 1


# -- HTTP Digest --------------------------------------------------------------------------


def test_one_request_carries_one_login(connect: Connect) -> None:
    """With both, a device that checks both counts a wrong password twice per request."""
    camera = FakeCamera(digest_only=True)
    client = connect(camera)
    client.get_device_information()
    client.get_device_information()
    assert camera.logins == ["", "ws", "", "http", "http"]


def test_a_wrong_password_costs_one_login_of_each_kind(connect: Connect) -> None:
    camera = FakeCamera(digest_only=True, password="different")
    client = connect(camera)
    for _ in range(3):
        with pytest.raises(OnvifAuthError):
            client.get_device_information()
    assert [login for login in camera.logins if login] == ["ws", "http"]


def test_basic_is_sent_only_when_asked_for(connect: Connect) -> None:
    """It is the password in readable form, and one more refused login."""
    offered: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        offered.append(request.headers.get("Authorization", "").split(" ")[0])
        return httpx2.Response(401, headers=challenge)

    challenge: dict[str, str] = {}
    with pytest.raises(OnvifAuthError):
        connect(handler).get_users()
    assert offered == ["", ""]
    offered.clear()
    challenge["WWW-Authenticate"] = 'Basic realm="cam"'
    with pytest.raises(OnvifAuthError):
        connect(handler).get_users()
    assert offered == ["", "", "Basic"]


@pytest.mark.parametrize(
    ("challenge", "offered"),
    [
        ('Digest realm="cam", nonce="n"', ["DigestAuth"]),
        ('Basic realm="cam"', ["DigestAuth", "BasicAuth"]),
        ("", ["DigestAuth", "BasicAuth"]),
    ],
)
def test_a_refused_snapshot_is_not_asked_for_again_in_plain_text(
    monkeypatch: pytest.MonkeyPatch, challenge: str, offered: list[str]
) -> None:
    seen: list[str] = []

    def refuse(*, auth: httpx2.Auth, **_: Any) -> tuple[int, bytes, str]:
        seen.append(type(auth).__name__)
        return 401, b"", challenge

    monkeypatch.setattr(transport, "_snapshot_get", refuse)
    with pytest.raises(OnvifAuthError):
        transport.fetch_snapshot_bytes(
            snapshot_uri="http://cam/snapshot.jpg", credentials=OnvifCredentials("admin", "x")
        )
    assert seen == offered


def test_a_request_that_must_not_log_in_ignores_a_challenge(connect: Connect) -> None:
    camera = FakeCamera(digest_only=True, open_reads=False)
    client = connect(camera, credentials=OnvifCredentials())
    with pytest.raises(OnvifAuthError):
        client.get_system_date_time()
    assert camera.logins == [""]


def test_subscription_requests_reuse_the_http_login(connect: Connect) -> None:
    camera = FakeCamera(digest_only=True)
    client = connect(camera)
    client.get_device_information()
    before = len(camera.requests)
    for _ in range(3):
        client.events_pull_messages(subscription_url=_SUBSCRIPTION)
    assert camera.logins[before:] == ["http"] * 3
    body = camera.requests[-1].content.decode()
    assert f'<wsa:To s:mustUnderstand="1">{_SUBSCRIPTION}</wsa:To>' in body
    assert "PullMessagesRequest</wsa:Action>" in body


def test_a_device_that_insists_on_both_logins(connect: Connect) -> None:
    camera = FakeCamera(needs_both=True)
    with pytest.raises(OnvifAuthError):
        connect(camera).get_device_information()
    client = connect(camera, ws_security_with_http_auth=True)
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert camera.logins[-2:] == ["ws+http", "ws+http"]


@pytest.mark.skipif(
    tuple(int(part) for part in httpx2.__version__.split(".")[:3]) < (2, 16, 1),
    reason="httpx2 for Python 3.10 reads only the usual spelling",
)
@pytest.mark.parametrize(
    "challenge",
    ['Digest Realm="cam", Nonce="abc", QOP="auth"', 'Digest realm = "cam", nonce = "abc"'],
)
def test_unusual_digest_challenges_are_understood(connect: Connect, challenge: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if "Authorization" in request.headers:
            return FakeCamera.soap("<GetUsersResponse/>")
        return httpx2.Response(401, headers={"WWW-Authenticate": challenge})

    assert connect(handler).get_users() == []


# -- how devices word a refused login -----------------------------------------------------


def _reason(text: str) -> str:
    return (
        "<s:Fault><s:Code><s:Value>s:Sender</s:Value></s:Code>"
        f"<s:Reason><s:Text>{text}</s:Text></s:Reason></s:Fault>"
    )


@pytest.mark.parametrize(
    "text",
    [
        "Wsse authorized time check failed",
        "Invalid username or wrong password",
        "The security token has expired",
        "Nonce was already used",
        "The credentials are not valid",
        "Authentication failed",
    ],
)
def test_a_freely_worded_refusal_is_recognised(connect: Connect, text: str) -> None:
    camera = FakeCamera(password="different", refusal=_reason(text))
    client = connect(camera)
    for _ in range(3):
        with pytest.raises(OnvifAuthError):
            client.get_device_information()
    assert camera.refused == 1


def test_a_free_wording_for_a_wrong_clock_is_recovered_from(connect: Connect) -> None:
    camera = FakeCamera(ahead_s=900, refusal=_reason("Wsse authorized time check failed"))
    assert connect(camera).get_device_information()["Manufacturer"] == "CP PLUS"


def _coded(code: str, text: str) -> str:
    return (
        f"<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>{code}</s:Value>"
        f"</s:Subcode></s:Code><s:Reason><s:Text>{text}</s:Text></s:Reason></s:Fault>"
    )


@pytest.mark.parametrize("proven", [False, True])
def test_a_password_the_device_finds_too_weak_is_not_a_refused_login(
    connect: Connect, proven: bool
) -> None:
    camera = FakeCamera()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if FakeCamera.operation(request) == "CreateUsers":
            return FakeCamera.soap(_coded("ter:PasswordTooWeak", "Invalid password"), status=400)
        return camera.handler(request)

    client = connect(handler, password_text_fallback=True)
    if proven:
        client.get_device_information()
    with pytest.raises(OnvifFaultError, match="Invalid password"):
        client.create_user(username="guest", password="1", user_level="User")
    assert client.get_device_information()["Manufacturer"] == "CP PLUS"
    assert not any("#PasswordText" in r.content.decode() for r in camera.requests)


@pytest.mark.parametrize(
    ("operation", "text"),
    [
        ("SetUser", "Invalid username"),
        ("FindEvents", "Invalid timestamp in StartPoint"),
        ("GetReplayUri", "Timestamp out of range"),
        ("SetClientCertificateMode", "Client authentication is not supported"),
    ],
)
def test_loose_words_about_the_request_itself(operation: str, text: str) -> None:
    named = ENVELOPE.format(body=_coded("ter:InvalidArgVal", text))
    assert not parsers.fault_is_auth(named, operation)
    assert parsers.fault_is_auth(named, "GetProfiles")
    unnamed = ENVELOPE.format(body=_reason(text))
    assert parsers.fault_is_auth(unnamed, operation), "could be the login: do not repeat it"
    assert not parsers.fault_is_auth(unnamed, operation, login_proven=True)


def test_access_control_credentials_are_not_a_login() -> None:
    """There a credential is a card: "not found" must not read as a refused password."""
    fault = ENVELOPE.format(body=_reason("Credential token not found"))
    assert parsers.fault_is_auth(fault)
    assert parsers.fault_is_auth(fault, "GetProfiles")
    for operation in ("DeleteCredential", "ModifyAccessProfile", "GetCredentialState"):
        assert not parsers.fault_is_auth(fault, operation)
        refused = ENVELOPE.format(body=NOT_AUTHORIZED)
        assert parsers.fault_is_auth(refused, operation)


# -- how far a request got ----------------------------------------------------------------


def _failing(error: type[httpx2.TransportError], calls: list[str]) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(FakeCamera.operation(request))
        raise error("no answer", request=request)

    return handler


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx2.ConnectTimeout, OnvifTimeoutError),
        (httpx2.ConnectError, OnvifTransportError),
    ],
)
def test_a_host_that_never_answered_is_not_tried_again(
    connect: Connect, error: type[httpx2.TransportError], expected: type[OnvifTransportError]
) -> None:
    calls: list[str] = []
    client = connect(_failing(error, calls), retries=2)
    with pytest.raises(expected, match="could not connect") as failure:
        client.get_device_information()
    assert (failure.value.stage, failure.value.retryable) == ("connect", False)
    assert len(calls) == 1


def test_a_device_that_answered_before_is_only_busy(connect: Connect) -> None:
    camera = FakeCamera()
    attempts: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        attempts.append(1)
        if len(attempts) > 1:
            raise httpx2.ConnectTimeout("queue full", request=request)
        return camera.handler(request)

    client = connect(handler, retries=2, clock_offset_s=0.0)
    client.get_device_information()
    with pytest.raises(OnvifTimeoutError) as failure:
        client.get_device_information()
    assert (failure.value.stage, failure.value.retryable) == ("busy", True)
    assert len(attempts) == 4


@pytest.mark.parametrize("error", [httpx2.ConnectTimeout, httpx2.ConnectError])
def test_connecting_to_an_unreachable_host_says_so_every_time(
    connect: Connect, error: type[httpx2.TransportError]
) -> None:
    """It used to end in "does not advertise a Media service"."""
    calls: list[str] = []
    client = connect(_failing(error, calls), discover=True)
    for call in (client.connect, client.connect, client.get_profiles):
        with pytest.raises(OnvifTransportError) as failure:
            call()
        assert failure.value.stage == "connect"
    assert calls == ["GetServices"] * 3


def test_a_device_is_discovered_once_it_is_back(connect: Connect) -> None:
    camera = FakeCamera()
    away = [True]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if away[0]:
            raise httpx2.ConnectError("rebooting", request=request)
        return camera.handler(request)

    client = connect(handler, discover=True)
    with pytest.raises(OnvifTransportError):
        client.get_profiles()
    away[0] = False
    assert client.get_profiles()[0]["token"] == "P0"


def test_a_device_too_busy_to_list_its_services_is_asked_again(connect: Connect) -> None:
    camera = FakeCamera()
    busy = [True]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if busy[0] and FakeCamera.operation(request) == "GetServices":
            return httpx2.Response(503)
        return camera.handler(request)

    client = connect(handler, discover=True, retries=0)
    client.connect()
    with pytest.raises(OnvifServiceUnavailableError):
        client.get_profiles()
    busy[0] = False
    assert client.get_profiles()[0]["token"] == "P0"


def test_the_reason_a_service_is_missing_can_be_raised_many_times(connect: Connect) -> None:
    client = connect(lambda _request: httpx2.Response(503), retries=0, services={"media": ""})
    client.connect()
    depths = set()
    for _ in range(20):
        with pytest.raises(OnvifServiceUnavailableError) as failure:
            client.get_profiles()
        depths.add(len(failure.traceback))
    assert len(depths) == 1


def test_an_open_circuit_breaker_does_not_end_discovery(connect: Connect) -> None:
    camera = FakeCamera()
    away = [True]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if away[0]:
            raise httpx2.ConnectError("off", request=request)
        return camera.handler(request)

    client = connect(handler, discover=True, breaker_key="cam", breaker_threshold=2)
    for expected in ("could not connect", "could not connect", "breaker open"):
        with pytest.raises(OnvifTransportError, match=expected):
            client.get_profiles()
    away[0] = False
    _inner(client)._breaker.record_success("cam")
    assert client.get_profiles()[0]["token"] == "P0"


def test_a_device_without_a_service_list_is_asked_once(connect: Connect) -> None:
    camera = FakeCamera()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if FakeCamera.operation(request) in ("GetServices", "GetCapabilities"):
            camera.requests.append(request)
            return FakeCamera.soap(_coded("ter:ActionNotSupported", "Not implemented"), status=500)
        return camera.handler(request)

    client = connect(handler, discover=True)
    for _ in range(3):
        with pytest.raises(OnvifCapabilityMissingError):
            client.get_profiles()
    assert camera.operations() == ["GetServices"]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, "<!DOCTYPE html><html><body>Router login</body></html>"),
        (200, "\n <html><head/></html>"),
        (404, "<html><body>Not found</body></html>"),
        (200, "ok"),
        (200, ""),
        (404, ""),
    ],
)
def test_a_web_server_is_not_a_camera(connect: Connect, status: int, body: str) -> None:
    client = connect(lambda _request: httpx2.Response(status, text=body), discover=True)
    assert not client.connect().endpoint.services
    with pytest.raises(OnvifTransportError, match="not an ONVIF service") as failure:
        client.get_profiles()
    assert failure.value.stage == "not_onvif"


def test_a_mime_message_is_not_taken_for_a_web_page(connect: Connect) -> None:
    """Some devices send a log as an attachment."""
    client = connect(lambda _request: httpx2.Response(200, text="--b\r\nContent-ID: <x>\r\n"))
    assert client.get_users() == []


def test_a_byte_order_mark_does_not_hide_the_xml(connect: Connect) -> None:
    client = connect(lambda _r: httpx2.Response(200, text="\ufeff<GetUsersResponse/>"))
    assert client.get_users() == []


def test_an_empty_answer_is_fine_after_a_write(connect: Connect) -> None:
    client = connect(lambda _request: httpx2.Response(200, text=""), clock_offset_s=0.0)
    client.set_hostname("cam-1")
    refusing = connect(lambda _request: httpx2.Response(403, text=""), clock_offset_s=0.0)
    with pytest.raises(OnvifTransportError):
        refusing.set_hostname("cam-1")


def test_an_empty_answer_is_fine_from_a_device_known_to_speak_onvif(connect: Connect) -> None:
    """Some firmware answers a poll without news with nothing at all."""
    camera = FakeCamera()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if FakeCamera.operation(request) == "PullMessages":
            return httpx2.Response(200, text="")
        return camera.handler(request)

    client = connect(handler)
    client.get_device_information()
    assert client.events_pull_messages(subscription_url=_SUBSCRIPTION) == {"messages": []}


def test_other_errors_have_no_stage(connect: Connect) -> None:
    client = connect(lambda _request: FakeCamera.soap(_reason("Bad value"), status=400))
    with pytest.raises(OnvifFaultError) as fault:
        client.set_hostname("x")
    assert fault.value.stage == ""


def test_the_escape_hatch_can_still_force_a_login(connect: Connect) -> None:
    camera = FakeCamera()
    client = connect(camera)
    body = envelopes.device_get_system_date_time()
    client.call(
        service="device", operation="GetSystemDateAndTime", body_inner=body, require_auth=True
    )
    assert camera.logins == ["", "ws"]
