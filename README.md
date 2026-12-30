# onveef

onveef is a Python client library for ONVIF IP cameras, NVRs and access-control devices.
It builds SOAP requests in code instead of loading WSDL files, and includes a synchronous
client, an asyncio client and a command-line tool.

[PyPI](https://pypi.org/project/onveef/) ·
[Documentation](https://akshat-pandey16.github.io/onveef/) ·
[Changelog](https://github.com/Akshat-Pandey16/onveef/blob/main/CHANGELOG.md)

> This is a client library compatible with ONVIF devices. It is not ONVIF-certified and is
> not affiliated with or endorsed by the ONVIF trademark holder.

## Why

Most Python ONVIF clients use [zeep](https://pypi.org/project/zeep/), which loads and parses
the ONVIF WSDL and XSD files at runtime. onveef does not use zeep or WSDL files:

- `onveef.envelopes` builds each request body and `onveef.parsers` turns each response into
  dicts and lists. Both are plain functions over strings with no network I/O, so the tests
  run them on XML alone, without a device.
- Responses are parsed with `defusedxml`, and values placed into requests are XML-escaped.
- The only runtime dependencies are [`httpx2`](https://github.com/pydantic/httpx2), the
  maintained continuation of `httpx`, and `defusedxml`.

## Install

```bash
pip install onveef
```

Requires Python 3.10 or newer.

## Quick start

```python
from onveef import OnvifClient

with OnvifClient("192.168.1.64", 80, "admin", "secret") as cam:
    print(cam.get_device_information())
    for profile in cam.get_profiles():
        token = profile["token"]
        print(token, cam.get_stream_uri(profile_token=token))
        image, content_type = cam.get_snapshot(profile_token=token)
```

The client finds the device's service endpoints on its first call. The first argument can
also be `host:port` or a full `http(s)://.../onvif/device_service` URL, and `use_https=True`
builds an `https://` URL. Methods return dicts and lists; `onveef.models` has dataclasses for
the common ones, such as `models.Profile.from_dict(cam.get_profiles()[0])`.

`AsyncOnvifClient` takes the same arguments and has the same methods, with `aclose()` in
place of `close()`:

```python
import asyncio
from onveef import AsyncOnvifClient

async def main() -> None:
    async with AsyncOnvifClient("192.168.1.64", 80, "admin", "secret") as cam:
        print(await cam.get_device_information())
        for profile in await cam.get_profiles():
            print(await cam.get_stream_uri(profile_token=profile["token"]))

asyncio.run(main())
```

## Command line

Installing the package adds an `onveef` command (`python -m onveef` also works):

```bash
onveef discover                                   # WS-Discovery on the local network
onveef locate 192.168.1.64                        # find the ONVIF URL without WS-Discovery
onveef info 192.168.1.64 -u admin -p secret       # manufacturer, model, firmware, serial
onveef --json profiles 192.168.1.64 -u admin -p secret
onveef stream-uri 192.168.1.64 -u admin -p secret --with-credentials
onveef snapshot 192.168.1.64 -u admin -p secret -o frame.jpg
onveef ptz 192.168.1.64 -u admin -p secret goto --preset 1   # or presets, status, move, stop
onveef events 192.168.1.64 -u admin -p secret --topic 'tns1:RuleEngine//.' --count 5
onveef raw 192.168.1.64 -u admin -p secret --operation GetHostname --builder device_get_hostname
onveef dump 192.168.1.64 -u admin -p secret -d fixtures/mycam  # save responses as fixtures
```

The other commands are `services` and `capabilities`. The global flags `--json` and `-v`
(debug logging) go before the command name. Device commands also accept `--port`, `--https`,
`--no-verify`, `--timeout`, `--no-rewrite-host` and `--password-text-fallback`; see
`onveef <command> --help` and the [CLI page](https://akshat-pandey16.github.io/onveef/cli/).

## Finding devices

```python
from onveef import wsdiscovery

for dev in wsdiscovery.discover(timeout_s=3.0):
    print(dev.name, dev.device_service, dev.hardware)
```

`discover()` probes from each local IPv4 address it finds, because a socket bound to
`0.0.0.0` sends from one interface only and a host running Docker has several. It sends
three probes per address, spread over the listening time, because UDP multicast can lose
one. Pass `interface_ip=`, `probes=` or `ipv6=True` to change this. `probe_device()` sends a
unicast probe to one address, and `discover_async()` is the asyncio version (IPv4 only).

Some cameras do not answer WS-Discovery. `find_device_service()` tries the usual ONVIF ports
(80, 8080, 8000, 8899, 2020, 8081, 81, 8088, 443, 8443) and paths with an unauthenticated
`GetSystemDateAndTime`, so no credentials are sent, and returns the first URL that answers:

```python
url = wsdiscovery.find_device_service("192.168.1.64")  # None if nothing answered
cam = OnvifClient(url, username="admin", password="secret")
```

### Addresses behind NAT

Many cameras report their own idea of their address in service URLs, event subscription URLs
and stream URIs: a private DHCP address, `0.0.0.0`, or `http://` when you connected over HTTPS.
Behind NAT, a port forward or a Docker bridge, that address cannot be reached. The client
rewrites service URLs, subscription URLs, and stream, snapshot and replay URIs to the host
you connected to:

```python
cam = OnvifClient("203.0.113.9:8000", username="admin", password="secret")
cam.get_stream_uri(profile_token=token)
# device reports: rtsp://192.168.1.64:554/Streaming/101
# returned:       rtsp://203.0.113.9:554/Streaming/101
cam.get_stream_uri(profile_token=token, with_credentials=True)
# rtsp://admin:secret@203.0.113.9:554/Streaming/101
```

HTTP and HTTPS URLs take the scheme, host and port you connected with. RTSP URIs keep their
own port. `rewrite_host=False` turns the rewrite off, and the helpers are in `onveef.urls`.
`with_credentials=True` adds percent-encoded credentials (`p@ss` becomes `p%40ss`), the form
that ffmpeg, OpenCV, GStreamer and go2rtc expect.

## Changing settings

ONVIF `Set*Configuration` calls replace the whole configuration, so changing only the bit
rate means sending the resolution, frame rate, GOP, profile, rate control and multicast
settings back unchanged. `update_video_encoder_configuration()` reads the configuration,
applies your change, checks it against the encoder's options and writes it back. It writes
over Media2 when the camera has it and falls back to Media1 if Media2 refuses, except for
H.265, which Media1 cannot express.

```python
from onveef import OnvifValidationError

cam.update_video_encoder_configuration(configuration_token="VE0", bitrate_kbps=2048)
try:
    cam.update_video_encoder_configuration(configuration_token="VE0", frame_rate=27.5)
except OnvifValidationError as exc:
    print(exc.errors)  # {'frame_rate': ['27.5 fps is not offered; choose one of 1, 2, ...']}
cam.get_video_encoder_options_merged(configuration_token="VE0")  # what the encoder accepts
```

`imaging_update_settings()` does the same for imaging. It also copies each block's required
mode from the current settings, so you can change one exposure limit without knowing the
exposure mode:

```python
cam.imaging_update_settings(video_source_token="VS0", exposure_max_time=33333, brightness=55)
cam.imaging_get_options_normalized(video_source_token="VS0")  # ranges and modes on offer
```

The plain setters (`set_video_encoder_configuration`, `set_audio_encoder_configuration`,
`set_metadata_configuration`) read back the multicast settings, the session timeout and, for
metadata, the event filter when you do not pass them. `set_video_source_rotation()` keeps the
crop. `change_password(new_password=...)` keeps the user level, and for the client's own
account it switches the client to the new password.

To change something the typed methods do not cover, work on the whole setting. The `*_tree`
methods return it as nested dicts with every element the device sent (attributes as `@name`),
and write it back complete:

```python
category = "VideoEncoderConfiguration"  # or VideoSourceConfiguration, MetadataConfiguration, ...
encoder = cam.get_configurations_tree(category=category)[0]
encoder["RateControl"]["BitrateLimit"] = 2048
cam.set_configuration_tree(category=category, configuration=encoder)
cam.get_configuration_options_tree(category=category, configuration_token=encoder["@token"])
```

There are trees for profiles, any media configuration and its options, overlays, imaging, PTZ
configurations and device capabilities. Elements are written back in the ONVIF schema
namespace, so a vendor's own element under a namespace of its own may be refused.

## PTZ

```python
cam.ptz_continuous_move(profile_token=token, pan=0.5, tilt=0.0, zoom=0.0)
cam.ptz_stop(profile_token=token)
cam.ptz_goto_preset(profile_token=token, preset_token="1")

caps = cam.ptz_capabilities(profile_token=token)
if caps["click_to_center"]:  # x and y are fractions of the picture, from the top left
    cam.ptz_center(profile_token=token, x=0.8, y=0.3, pan_tilt_space=caps["fov_space"])
```

`ptz_capabilities()` sums up the profile's PTZ node and lens: move types and axes, presets,
preset tours, home position, focus and iris control, speed ranges and click-to-center.
Continuous, absolute and relative moves also take `pan_tilt_space=` and `zoom_space=`.
Preset tours are managed with `ptz_create_preset_tour()`, `ptz_modify_preset_tour()` and
`ptz_operate_preset_tour()`. `ptz_geo_move()` points a camera that reports a geo-location at
a coordinate.

## Events

`pull_point()` returns a managed pull-point subscription. It renews at half the lifetime the
device granted, keeps each long poll within a third of that lifetime, creates a new
subscription if the device drops the old one, and unsubscribes when the block exits:

```python
with cam.pull_point(topic_filter="tns1:RuleEngine//.") as sub:
    for message in sub:  # blocks in the device's long poll
        print(message["topic"], message["data"])
```

With `AsyncOnvifClient`, use `async with` and `async for`. The unmanaged calls
(`events_create_pull_point`, `events_pull_messages`, `events_renew`) are also available.

For push delivery, the device POSTs WS-BaseNotification `Notify` messages to an HTTP endpoint
you run. `events_subscribe()` creates the subscription, and `parsers.parse_notification()`
turns each request body into the same message dicts as `pull_point()` (`topic`, `utc_time`,
`property_operation`, `source`, `data`). It returns `[]` for malformed input instead of
raising.

```python
from onveef import parsers

sub = cam.events_subscribe(
    consumer_address="http://192.0.2.10:9000/onvif-events",
    topic_filter="tns1:RuleEngine//.",
    termination_time="PT60S",
)
# In your HTTP handler, for each POST body (as str):
for message in parsers.parse_notification(body):
    print(message["topic"], message["utc_time"], message["data"])
# Renew before termination_time, or the device drops the subscription.
cam.events_renew(subscription_url=sub["subscription_url"], termination_time="PT60S")
cam.events_unsubscribe(subscription_url=sub["subscription_url"])
```

## Authentication and options

Requests are signed with a WS-Security `UsernameToken` (PasswordDigest). A device that
answers with an HTTP `401` challenge gets HTTP Digest or Basic instead.

Cameras lock an account after a few refused logins, so the client spends as few as it can:

- Before its first login it asks the device for its time, without a login, and signs on that
  clock. `GetServices` and `GetCapabilities` are sent without a login too, unless the device
  insists on one.
- A refused login is not sent again for five minutes. Calls in that time raise
  `OnvifAuthError` with `stage == "held"` without asking the device. Set the time with
  `auth_refusal_cooldown_s`.
- After a refusal the client measures the clock again, at most once a minute. If the offset
  moved, it signs the request on the new clock and retries once; wrong credentials leave the
  offset unchanged and cause no retry.
- Once a login has worked (`cam.login_proven`), a refusal is about the account's rights. It
  raises `OnvifPermissionError`, a subclass of `OnvifAuthError`, and holds nothing back.

Until a login has worked, missing rights look exactly like a wrong password, so a refusal on
the very first call holds the login back in both cases. And each call you start before the
first one has succeeded is a login of its own: make one call every account may make, such as
`get_profiles()`, and only then run several at once.

Save `cam.clock_offset_s` (or receive it through `on_clock_resync`) and pass it to the next
client for the same device, so that client signs on the right clock without asking:

```python
cam = OnvifClient(host, 80, user, password, clock_offset_s=saved_offset,
                  on_clock_resync=lambda offset: store(device_id, offset))
```

| Option | Default | Meaning |
|---|---|---|
| `verify_tls` | `True` | TLS verification. Also accepts `False`, a CA bundle path or an `ssl.SSLContext`; pin a self-signed certificate rather than turning verification off. |
| `rewrite_host` | `True` | Rewrite service, subscription and media URLs to the host you connected to. |
| `http_auth` | `"auto"` | HTTP auth for a `401` challenge: `"auto"` (what the device asks for, Digest before Basic), `"digest"`, `"basic"` or `"none"`. Sent instead of the WS-Security header. After the first challenge, later requests send it up front. |
| `ws_security_with_http_auth` | `False` | Send the WS-Security header together with HTTP auth, for the rare device that insists on both. A device that checks both then counts a wrong password twice. |
| `auth_refusal_cooldown_s` | `300` | Seconds a login the device refused is not sent again. `0` turns this off. |
| `password_text` | `False` | Send the WS-Security password as `PasswordText` (plain text) instead of a digest. |
| `password_text_fallback` | `False` | After a refused digest login, retry with `PasswordText`, and keep using it if it works. Over plain HTTP this sends the password in clear text, so enable it per device. |
| `clock_offset_s` | `None` | Seconds the device clock is ahead of this host, for example a value saved from an earlier client. `None` reads the device clock before the first login; `0.0` signs on this host's clock, for a device that never answers that, or reports a wrong time but expects the right one. |
| `on_clock_resync` | `None` | Called with the offset each time the client measures the device clock. |
| `ws_timestamp` | `False` | Add a `wsu:Timestamp` (`Created` and `Expires`) to the security header, for strict devices. |
| `retries` | `2` | Retries with jittered backoff after transient failures, for read operations (`Get*`, `Find*`) only. |
| `breaker_key` | `None` | Turn on a per-client circuit breaker under this key. Tune it with `breaker_window_s` (60), `breaker_threshold` (3) and `breaker_open_s` (30). |
| `timeout_s` | `5.0` | Timeout for connect, read, write and pool. Override with `connect_timeout_s` and `read_timeout_s`. `PullMessages` and `Get*SearchResults` extend the read timeout for that request only. |
| `max_response_bytes` | 8 MiB | Limit on one response body, checked while it streams in. |
| `auto_discover` | `True` | Discover the service endpoints on first use. Defaults to `False` when you pass a pre-built `endpoint=OnvifEndpoint(...)` (with `credentials=OnvifCredentials(...)`) instead of a host. |
| `transport`, `proxy`, `http_client` | `None` | An `httpx2` transport (for example `httpx2.MockTransport` in tests), a proxy URL, or your own `httpx2.Client`, which `close()` leaves open. |

Every error is an `OnvifError` with a suggested HTTP `status_code`, a stable `code`, whether it
is `retryable`, and a `stage` that says how far the request got:

| `stage` | Meaning |
|---|---|
| `"connect"` | No connection, and the device has never answered this client: switched off, or a wrong address or port. Not retried. |
| `"busy"` | No connection, but the device has answered before. Retried like any transient failure. |
| `"not_onvif"` | Something answered, but not an ONVIF service: a web page, for example. |
| `"held"` | Not sent, because the device refused this login moments ago. |
| `""` | Everything else: the class and message say what happened. |

Snapshots (`get_snapshot()`, `fetch_snapshot_bytes()`) use HTTP Digest, then Basic if the
device offers it, and verify TLS by default. Logs go to the `onveef` logger; at `DEBUG` it shows retries, auth
fallbacks and clock resyncs.

## ONVIF coverage

Full means every operation in the service's current ONVIF WSDL is implemented. For Partial
rows, the last column lists what is implemented. The
[API reference](https://akshat-pandey16.github.io/onveef/api/clients/) documents each method.

| Service | Coverage | Implemented |
|---|---|---|
| Device management | Partial | Device information, services and capabilities, date and time, hostname, users and `change_password`, scopes, network interfaces (IPv4 and IPv6), protocols, gateway, DNS, NTP, link-local addressing (zero configuration), discovery mode, system log, reboot, factory default, starting a firmware upgrade or system restore, geo-location. Certificates, 802.1X and storage are read-only. |
| Media (Profile S) | Partial | Profiles, stream and snapshot URIs, video and audio sources, encoder, source, metadata and audio output configurations with their options and setters, OSD, video source modes and rotation, multicast, encoder instance counts. |
| Media2 (Profile T) | Partial | Profiles, adding and removing configurations, encoder options, audio decoder (backchannel) configurations, privacy masks (get and delete), sync point. |
| PTZ | Partial | Continuous, absolute, relative and geo moves, stop, click-to-center, presets, home position, preset tours, nodes, status, configurations and options, auxiliary commands. |
| Imaging | Full | Settings, options, status, focus move and stop, presets. |
| Events | Partial | Event properties, pull-point (managed and manual), push subscriptions, sync point. |
| Analytics (Profile M) | Partial | Rules and analytics modules (create, modify, delete), supported rules and modules. |
| Recording (Profile G) | Partial | Recordings and tracks (create, configure, delete), recording jobs (create, delete, mode, state), recording options. |
| Replay (Profile G) | Full | Replay URI and configuration. `onveef.replay` builds the RTSP replay headers and decodes the RTP replay header extension. |
| Search (Profile G) | Partial | Finding recordings, events, PTZ positions and metadata, search results and state, recording summary, media attributes. |
| DeviceIO | Partial | Relay outputs and digital inputs with their options, serial ports. |
| Access control, doors, credentials, schedules (Profile A/C) | Partial | Access points and areas, door state and commands (access, lock, unlock, double lock, block, lock down, lock open), credentials, access profiles, schedules, special-day groups. |
| WS-Discovery | Partial | Multicast and unicast Probe, optional IPv6, plus `find_device_service()` over HTTP. |

## Not yet supported

The main gaps:

- Receiver service (`GetReceivers`, `CreateReceiver` and the rest).
- Device management: certificate, 802.1X and storage configuration writes, IP address
  filters, access policy, dynamic DNS, remote user, password policies.
- Media: single-item `Get*Configuration` calls and most `GetCompatible*Configurations` calls.
- Media2: privacy mask create and modify, audio clips, WebRTC configuration.
- PTZ: `MoveAndStartTracking`.
- Events and analytics: `Seek`, event brokers (MQTT), rule and module options, supported
  metadata.
- Recording, search and DeviceIO: exports, recording job configuration, image and
  natural-language search, video outputs, serial port configuration and commands.
- Access control: creating or changing access points, areas and doors; credential
  identifiers, format types, whitelists and blacklists; the authentication behavior service.
- WS-Discovery: Hello, Bye and Resolve messages.

## Design notes

- `onveef.envelopes` and `onveef.parsers` do no I/O. The network code is in
  `onveef.transport`, `onveef.atransport` and `onveef.wsdiscovery`.
- `OnvifClient` is the transport plus one mixin per service area in `onveef/ops/` (device,
  media, PTZ, imaging, events, analytics, recording, access control), and `onveef/aops/` has
  the asyncio versions. `tests/test_api_surface.py` fails if the two clients differ.
- A call to a service the device does not advertise raises `OnvifCapabilityMissingError`
  instead of a SOAP fault. To check first, call `cam.connect()` and then
  `cam.endpoint.has("ptz")`.
- Relay and digital-input calls use the DeviceIO service when the device has one, and the
  device service otherwise.
- Timeouts and retry limits are set per request, so a long `PullMessages` poll does not
  change concurrent calls. Lazy service discovery holds a lock in both clients.
- Redirects are not followed. Requests use `application/soap+xml`, then `text/xml` if the
  device rejects that content type.
- Parsers return empty results for malformed XML (`test_every_parser_tolerates_junk_input`),
  and a test fails if a builder or parser has no caller.

## Contributing

Bug reports, pull requests and recorded responses from real devices are welcome.
[CONTRIBUTING.md](https://github.com/Akshat-Pandey16/onveef/blob/main/CONTRIBUTING.md)
covers the development setup (`uv sync --extra dev`, then `ruff`, `mypy` and `pytest`) and
capturing fixtures with `onveef dump`, which sends only `Get*` requests and replaces serial
numbers, MAC and IP addresses by default. `tests/fixtures` has Axis, CP Plus, Dahua,
Hikvision and Reolink responses; other vendors are wanted. Report security issues privately
([SECURITY.md](https://github.com/Akshat-Pandey16/onveef/blob/main/SECURITY.md)).

## License

Apache License 2.0. See [LICENSE](https://github.com/Akshat-Pandey16/onveef/blob/main/LICENSE).
