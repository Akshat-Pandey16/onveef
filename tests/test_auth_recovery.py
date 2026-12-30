"""Logins a device wrongly refuses: clock skew, HTTP Digest, and how cameras say "no"."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import httpx2
import pytest

from fakecamera import DEVICE, ENVELOPE, NOT_AUTHORIZED, PASSWORD, FakeCamera
from onveef import parsers
from onveef.aclient import AsyncOnvifClient
from onveef.client import OnvifClient, OnvifCredentials, OnvifEndpoint
from onveef.exceptions import OnvifAuthError, OnvifFaultError


def _client(camera: FakeCamera, **kwargs: object) -> OnvifClient:
    return OnvifClient(
        endpoint=OnvifEndpoint(device_xaddr=DEVICE, services={"device": DEVICE}),
        credentials=OnvifCredentials("admin", PASSWORD),
        transport=httpx2.MockTransport(camera.handler),
        **kwargs,  # type: ignore[arg-type]
    )


def _async_client(camera: FakeCamera, **kwargs: object) -> AsyncOnvifClient:
    return AsyncOnvifClient(
        endpoint=OnvifEndpoint(device_xaddr=DEVICE, services={"device": DEVICE}),
        credentials=OnvifCredentials("admin", PASSWORD),
        transport=httpx2.MockTransport(camera.handler),
        **kwargs,  # type: ignore[arg-type]
    )


def test_the_camera_refusal_is_recognised_as_an_auth_error() -> None:
    """HTTP 400 + "…the sender is not authorized" used to surface as a generic fault."""
    assert parsers.fault_is_auth(ENVELOPE.format(body=NOT_AUTHORIZED))


@pytest.mark.parametrize(
    "fault",
    [
        "<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>"
        "wsse:FailedAuthentication</s:Value></s:Subcode></s:Code><s:Reason><s:Text>"
        "The security token could not be authenticated or authorized</s:Text></s:Reason>"
        "</s:Fault>",
        "<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>"
        "wsse:InvalidSecurity</s:Value></s:Subcode></s:Code><s:Reason><s:Text>"
        "An error was discovered processing the header</s:Text></s:Reason></s:Fault>",
        "<s:Fault><s:Code><s:Value>s:Sender</s:Value></s:Code><s:Reason>"
        "<s:Text>Sender not Authorized</s:Text></s:Reason></s:Fault>",
    ],
)
def test_every_spelling_of_a_refused_login_is_an_auth_error(fault: str) -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text=ENVELOPE.format(body=fault))

    client = OnvifClient(
        endpoint=OnvifEndpoint(device_xaddr=DEVICE, services={"device": DEVICE}),
        transport=httpx2.MockTransport(handler),
    )
    with client, pytest.raises(OnvifAuthError):
        client.get_hostname()


def test_a_fault_that_is_not_about_the_login_is_still_a_fault() -> None:
    fault = (
        "<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>ter:InvalidArgVal"
        "</s:Value></s:Subcode></s:Code><s:Reason><s:Text>Bad hostname</s:Text></s:Reason>"
        "</s:Fault>"
    )
    assert not parsers.fault_is_auth(ENVELOPE.format(body=fault))
    client = OnvifClient(
        endpoint=OnvifEndpoint(device_xaddr=DEVICE, services={"device": DEVICE}),
        transport=httpx2.MockTransport(
            lambda _r: httpx2.Response(400, text=ENVELOPE.format(body=fault))
        ),
    )
    with client, pytest.raises(OnvifFaultError):
        client.set_hostname("x y")


def test_clock_resync_reads_the_camera_time_without_credentials() -> None:
    """The clock read must not carry the very WS-Security stamp the device is refusing."""
    camera = FakeCamera(ahead_s=60)
    resyncs: list[float] = []
    with _client(camera, clock_offset_s=0.0, on_clock_resync=resyncs.append) as client:
        assert client.get_device_information()["Manufacturer"] == "CP PLUS"
        assert client.clock_offset_s == pytest.approx(60, abs=2)
    assert camera.operations() == [
        "GetDeviceInformation",
        "GetSystemDateAndTime",
        "GetDeviceInformation",
    ]
    assert "UsernameToken" not in camera.requests[1].content.decode()
    assert resyncs == [pytest.approx(60, abs=2)]


async def test_async_clock_resync_reads_the_camera_time_without_credentials() -> None:
    camera = FakeCamera(ahead_s=-3600)
    resyncs: list[float] = []
    async with _async_client(camera, clock_offset_s=0.0, on_clock_resync=resyncs.append) as client:
        assert (await client.get_device_information())["Manufacturer"] == "CP PLUS"
        assert client.clock_offset_s == pytest.approx(-3600, abs=2)
    assert camera.operations() == [
        "GetDeviceInformation",
        "GetSystemDateAndTime",
        "GetDeviceInformation",
    ]
    assert resyncs == [pytest.approx(-3600, abs=2)]


def test_a_known_clock_offset_needs_no_failed_login() -> None:
    camera = FakeCamera(ahead_s=60)
    with _client(camera, clock_offset_s=60) as client:
        client.get_device_information()
    assert camera.operations() == ["GetDeviceInformation"]


async def test_async_known_clock_offset_needs_no_failed_login() -> None:
    camera = FakeCamera(ahead_s=60)
    async with _async_client(camera, clock_offset_s=60) as client:
        await client.get_device_information()
    assert camera.operations() == ["GetDeviceInformation"]


def test_rejected_credentials_cost_one_clock_read_and_no_second_login() -> None:
    """With the clock already right, a refused login is not retried (lockout risk)."""
    camera = FakeCamera(password="different")
    with _client(camera) as client, pytest.raises(OnvifAuthError):
        client.get_device_information()
    assert camera.operations() == ["GetSystemDateAndTime", "GetDeviceInformation"]


def test_the_clock_is_read_at_most_once_a_minute_on_repeated_refusals() -> None:
    camera = FakeCamera(password="different")
    with _client(camera) as client:
        for _ in range(3):
            with pytest.raises(OnvifAuthError):
                client.get_device_information()
    assert camera.operations().count("GetSystemDateAndTime") == 1


def test_a_long_lived_client_follows_a_clock_that_jumps_later() -> None:
    """A camera's clock moves after a reboot's NTP sync: the old offset must not stick."""
    camera = FakeCamera(ahead_s=60)
    with _client(camera) as client:
        client.get_device_information()
        camera.ahead_s = 600
        client._clock_checked_at -= 120  # the last clock read was over a minute ago
        assert client.get_device_information()["Manufacturer"] == "CP PLUS"
        assert client.clock_offset_s == pytest.approx(600, abs=2)


def test_http_digest_is_answered_up_front_once_the_device_asked_for_it() -> None:
    """A digest-only device used to cost a 401 round trip on every single request."""
    camera = FakeCamera(digest_only=True)
    with _client(camera) as client:
        client.get_device_information()
        first = len(camera.requests)
        client.get_device_information()
    later = camera.requests[first:]
    assert len(later) == 1
    assert later[0].headers["Authorization"].startswith("Digest ")


async def test_async_http_digest_is_answered_up_front() -> None:
    camera = FakeCamera(digest_only=True)
    async with _async_client(camera) as client:
        await client.get_device_information()
        first = len(camera.requests)
        await client.get_device_information()
    assert len(camera.requests) == first + 1


def test_plaintext_fallback_sticks_once_the_device_accepts_it() -> None:
    """Re-trying the digest first on every call hands the device a failed login each time."""
    sent: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = request.content.decode()
        sent.append(body)
        if "#PasswordText" in body or "GetSystemDateAndTime" in body:
            return httpx2.Response(
                200, text="<GetHostnameResponse><Name>cam</Name></GetHostnameResponse>"
            )
        return httpx2.Response(400, text=ENVELOPE.format(body=NOT_AUTHORIZED))

    client = OnvifClient(
        endpoint=OnvifEndpoint(device_xaddr=DEVICE, services={"device": DEVICE}),
        credentials=OnvifCredentials("admin", "pw"),
        password_text_fallback=True,
        transport=httpx2.MockTransport(handler),
    )
    with client:
        assert client.get_hostname() == "cam"
        before = len(sent)
        assert client.get_hostname() == "cam"
    assert len(sent) == before + 1
    assert "#PasswordText" in sent[-1]


def test_subscription_requests_recover_from_clock_skew_too() -> None:
    camera = FakeCamera(ahead_s=90)
    pulled: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/subscription"):
            body = request.content.decode()
            if not camera._ws_security_ok(body, datetime.now(timezone.utc) + timedelta(seconds=90)):
                return FakeCamera.soap(NOT_AUTHORIZED, status=400)
            pulled.append(body)
            return httpx2.Response(200, text="<PullMessagesResponse/>")
        return camera.handler(request)

    client = OnvifClient(
        endpoint=OnvifEndpoint(device_xaddr=DEVICE, services={"device": DEVICE}),
        credentials=OnvifCredentials("admin", PASSWORD),
        transport=httpx2.MockTransport(handler),
    )
    with client:
        client.events_pull_messages(subscription_url="http://cam/subscription")
        assert client.clock_offset_s == pytest.approx(90, abs=2)
    assert len(pulled) == 1


def test_a_client_signs_with_a_fresh_offset_after_another_call_fixed_it() -> None:
    """A request refused on a stale offset retries if a concurrent call already corrected it."""
    client = _client(FakeCamera())
    client._clock_offset_s = 60.0
    assert client._resync_clock(used_offset=0.0) is True
    client._clock_checked_at = time.monotonic()
    assert client._resync_clock(used_offset=60.0) is False
