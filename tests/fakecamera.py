"""A camera with its own clock and one account that checks, and counts, every login.

Modelled on a CP Plus (Dahua OEM) unit: it checks the WS-Security ``Created`` stamp against
its own clock on *every* request it authenticates — including ``GetSystemDateAndTime``, the
very call that measures the skew — and answers a refused login with HTTP 400 and
``ter:NotAuthorized`` / "…the sender is not authorized", a reason that matches neither
``NotAuthorized`` nor ``Sender not Authorized`` literally.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from collections.abc import Collection
from datetime import datetime, timedelta, timezone

import httpx2

DEVICE = "http://cam/onvif/device_service"
PASSWORD = "Lediscet@123"
_REALM = "Login to 4b1f"
_NEEDS_NO_LOGIN = ("GetSystemDateAndTime", "GetServices", "GetCapabilities")
ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:tt="http://www.onvif.org/ver10/schema" '
    'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
    'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
    'xmlns:ter="http://www.onvif.org/ver10/error"><s:Body>{body}</s:Body></s:Envelope>'
)
NOT_AUTHORIZED = (
    "<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>ter:NotAuthorized"
    '</s:Value></s:Subcode></s:Code><s:Reason><s:Text xml:lang="en">The action requested '
    "requires authorization and the sender is not authorized</s:Text></s:Reason></s:Fault>"
)
_REPLIES = {
    "GetServices": (
        "<tds:GetServicesResponse><tds:Service><tds:Namespace>"
        "http://www.onvif.org/ver10/media/wsdl</tds:Namespace><tds:XAddr>"
        "http://cam/onvif/media</tds:XAddr></tds:Service></tds:GetServicesResponse>"
    ),
    "GetProfiles": (
        '<trt:GetProfilesResponse><trt:Profiles token="P0"><tt:Name>main</tt:Name>'
        "</trt:Profiles></trt:GetProfilesResponse>"
    ),
    "GetDeviceInformation": (
        "<tds:GetDeviceInformationResponse><tds:Manufacturer>CP PLUS</tds:Manufacturer>"
        "<tds:Model>CP-UNC-TA21PL3</tds:Model></tds:GetDeviceInformationResponse>"
    ),
}


def _md5(value: str) -> str:
    return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()


class FakeCamera:
    """The camera; its :meth:`handler` goes into an ``httpx2.MockTransport``.

    Args:
        ahead_s: Seconds its clock is ahead of the real time.
        digest_only: Take HTTP Digest instead of WS-Security.
        needs_both: Take HTTP Digest and WS-Security, in one request.
        password: The password its account really has.
        denied: Operations the account has no rights for.
        open_reads: Answer the operations ONVIF exempts from a login without one.
        open_to_all: Operations it answers to anyone, even with a wrong login.
        refusal: The fault body it refuses a WS-Security login with.
    """

    def __init__(
        self,
        *,
        ahead_s: float = 0.0,
        digest_only: bool = False,
        needs_both: bool = False,
        password: str = PASSWORD,
        denied: Collection[str] = (),
        open_reads: bool = True,
        open_to_all: Collection[str] = (),
        refusal: str = NOT_AUTHORIZED,
    ) -> None:
        self.ahead_s = ahead_s
        self.digest_only = digest_only
        self.needs_both = needs_both
        self.password = password
        self.denied = denied
        self.open_reads = open_reads
        self.open_to_all = open_to_all
        self.refusal = refusal
        self.nonce = uuid.uuid4().hex
        self.requests: list[httpx2.Request] = []
        # noted on arrival: httpx2 adds the Authorization header to the same request object later
        self.logins: list[str] = []
        self.refused = 0

    def operations(self) -> list[str]:
        return [self.operation(request) for request in self.requests]

    @staticmethod
    def _login(request: httpx2.Request) -> str:
        """How a request logs in: ``""``, ``"ws"``, ``"http"`` or ``"ws+http"``."""
        given = {
            "ws": "UsernameToken" in request.content.decode(),
            "http": "Authorization" in request.headers,
        }
        return "+".join(kind for kind, present in given.items() if present)

    @staticmethod
    def operation(request: httpx2.Request) -> str:
        match = re.search(r"<s:Body><(?:\w+:)?(\w+)", request.content.decode())
        return match.group(1) if match else ""

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        login = self._login(request)
        self.requests.append(request)
        self.logins.append(login)
        body = request.content.decode()
        now = datetime.now(timezone.utc) + timedelta(seconds=self.ahead_s)
        operation = self.operation(request)
        if not login and self.open_reads and operation in _NEEDS_NO_LOGIN:
            return self.soap(_REPLIES.get(operation) or self._clock(now))
        if operation in self.open_to_all:
            return self.soap(f"<{operation}Response/>")
        wants_http = self.digest_only or self.needs_both
        if wants_http and not self._digest_ok(request):
            self.refused += bool(login)
            return self._challenge()
        if not self.digest_only and not self._ws_security_ok(body, now):
            self.refused += bool(login)
            return self.soap(self.refusal, status=400)
        if operation in self.denied:
            return self.soap(NOT_AUTHORIZED, status=400)
        if operation == "GetSystemDateAndTime":
            return self.soap(self._clock(now))
        return self.soap(_REPLIES.get(operation, f"<{operation}Response/>"))

    @staticmethod
    def soap(body: str, status: int = 200) -> httpx2.Response:
        return httpx2.Response(
            status,
            text=ENVELOPE.format(body=body),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
        )

    @staticmethod
    def _clock(now: datetime) -> str:
        return (
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:UTCDateTime>"
            f"<tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute>"
            f"<tt:Second>{now.second}</tt:Second></tt:Time><tt:Date><tt:Year>{now.year}"
            f"</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>"
            "</tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>"
        )

    def _challenge(self) -> httpx2.Response:
        return httpx2.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    f'Digest realm="{_REALM}",qop="auth", algorithm="MD5", '
                    f'nonce="{self.nonce}", opaque="", stale="false"'
                )
            },
        )

    def _ws_security_ok(self, body: str, now: datetime) -> bool:
        nonce = re.search(r"<wsse:Nonce[^>]*>([^<]+)<", body)
        created = re.search(r"<wsu:Created>([^<]+)<", body)
        digest = re.search(r"<wsse:Password[^>]*>([^<]+)<", body)
        if not (nonce and created and digest):
            return False
        expected = hashlib.sha1(
            base64.b64decode(nonce.group(1)) + created.group(1).encode() + self.password.encode(),
            usedforsecurity=False,
        ).digest()
        stamp = datetime.strptime(created.group(1), "%Y-%m-%dT%H:%M:%S.000Z").replace(
            tzinfo=timezone.utc
        )
        fresh = abs((stamp - now).total_seconds()) <= 5
        return fresh and base64.b64encode(expected).decode() == digest.group(1)

    def _digest_ok(self, request: httpx2.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Digest "):
            return False
        fields = dict(re.findall(r'(\w+)="?([^",]*)"?', header[len("Digest ") :]))
        ha1 = _md5(f"{fields.get('username')}:{_REALM}:{self.password}")
        ha2 = _md5(f"POST:{fields.get('uri')}")
        expected = _md5(
            f"{ha1}:{fields.get('nonce')}:{fields.get('nc')}:{fields.get('cnonce')}:"
            f"{fields.get('qop')}:{ha2}"
        )
        return fields.get("username") == "admin" and fields.get("response") == expected
