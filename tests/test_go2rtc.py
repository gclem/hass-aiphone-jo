"""Tests for the go2rtc bridge against a fake go2rtc server."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.aiphone_jo.const import (
    CONF_GO2RTC_PASSWORD,
    CONF_GO2RTC_URL,
    CONF_GO2RTC_USERNAME,
)
from custom_components.aiphone_jo.go2rtc import (
    PLACEHOLDER_SOURCE,
    RELAY_TIMEOUT,
    Go2RtcBridge,
    Go2RtcError,
    Go2RtcServer,
    _address_class,
    _pushed_summary,
    _sdp_summary,
    _session_path,
    async_check_server,
    async_get_server,
)

from .conftest import until
from .fake_go2rtc import (
    JANUS_OFFER,
    JPEG,
    TALK_OFFER,
    VIEWER_ANSWER,
    VIEWER_CANDIDATE,
    FakeGo2Rtc,
)


@pytest.fixture
async def bridge(hass: HomeAssistant, go2rtc: FakeGo2Rtc) -> Go2RtcBridge:
    """Bridge on the fake server."""
    server = async_get_server(hass, {})
    assert server is not None
    return Go2RtcBridge(server, "aiphone_jo_test")


async def test_server_from_home_assistant(
    hass: HomeAssistant, go2rtc: FakeGo2Rtc
) -> None:
    """The go2rtc run by Home Assistant is used by default."""
    server = async_get_server(hass, {})
    assert server is not None
    assert server.url == hass.data["go2rtc"].url
    await async_check_server(server)


async def test_server_from_options(hass: HomeAssistant) -> None:
    """A URL in the options takes precedence, with optional credentials."""
    hass.data["go2rtc"] = SimpleNamespace(
        url="http://192.0.2.1:11984/", session=async_get_clientsession(hass)
    )
    server = async_get_server(
        hass,
        {
            CONF_GO2RTC_URL: "http://192.0.2.2:1984",
            CONF_GO2RTC_USERNAME: "user",
            CONF_GO2RTC_PASSWORD: "example-password",
        },
    )
    assert server is not None
    assert server.url == "http://192.0.2.2:1984"
    assert server.session is not async_get_clientsession(hass)
    assert server.api("api/streams") == "http://192.0.2.2:1984/api/streams"


@pytest.mark.parametrize(
    "data", [None, SimpleNamespace(url=None, session=None), object()]
)
async def test_no_server(hass: HomeAssistant, data: object) -> None:
    """Without go2rtc, there is no server."""
    if data is not None:
        hass.data["go2rtc"] = data
    assert async_get_server(hass, {}) is None


async def test_check_server_failure(hass: HomeAssistant, socket_enabled: None) -> None:
    """An unreachable server is reported."""
    server = Go2RtcServer("http://127.0.0.1:9/", async_get_clientsession(hass))
    with pytest.raises(Go2RtcError):
        await async_check_server(server)


async def test_ensure_stream(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """The stream is created once, with the placeholder source."""
    await bridge.async_ensure_stream()
    await bridge.async_ensure_stream()
    assert go2rtc.puts == [("aiphone_jo_test", PLACEHOLDER_SOURCE)]
    assert go2rtc.streams["aiphone_jo_test"] == [PLACEHOLDER_SOURCE]


async def test_relay_supported(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """The relay needs go2rtc's RTSP server, reported by the API."""
    assert await bridge.async_relay_supported()
    go2rtc.rtsp = False
    assert not await bridge.async_relay_supported()


async def test_relay_supported_unreachable(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    """An unreachable server is an error, not a missing feature."""
    server = Go2RtcServer("http://127.0.0.1:9/", aiohttp.ClientSession())
    try:
        with pytest.raises(Go2RtcError):
            await Go2RtcBridge(server, "x").async_relay_supported()
    finally:
        await server.session.close()


async def test_ensure_relay(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """The relay re-reads the stream through ffmpeg, created once and never replaced."""
    await bridge.async_ensure_stream()
    await bridge.async_ensure_relay()
    await bridge.async_ensure_relay()
    source = f"ffmpeg:aiphone_jo_test#video=copy#audio=copy#timeout={RELAY_TIMEOUT}"
    assert bridge.relay == "aiphone_jo_test_live"
    assert go2rtc.puts == [
        ("aiphone_jo_test", PLACEHOLDER_SOURCE),
        ("aiphone_jo_test_live", source),
    ]
    await bridge.async_ingest(JANUS_OFFER)
    assert await bridge.async_frame(bridge.relay) == JPEG
    viewer = await bridge.async_open_viewer(lambda _: None, bridge.relay)
    await until(lambda: go2rtc.viewer_streams == ["aiphone_jo_test_live"])
    await viewer.async_close()


async def test_ingest(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """The offer is normalized for go2rtc and the answer restored for the relay."""
    await bridge.async_ensure_stream()
    answer = await bridge.async_ingest(JANUS_OFFER)
    name, sent = go2rtc.ingests[0]
    assert name == "aiphone_jo_test"
    assert "a=mid:0" in sent
    assert "sdes:mid" not in sent
    assert "a=group:BUNDLE audio video" in answer
    assert "a=mid:video" in answer


async def test_ingest_with_go2rtc_opening_the_encryption(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """go2rtc is told the relay only accepts DTLS, the relay that go2rtc opens it."""
    await bridge.async_ensure_stream()
    answer = await bridge.async_ingest(JANUS_OFFER, dtls_client=True)
    _, sent = go2rtc.ingests[0]
    assert "a=setup:actpass" not in sent
    assert sent.count("a=setup:passive\r\n") == 2
    assert "a=setup:passive" not in answer
    assert answer.count("a=setup:active\r\n") == 2
    report = await bridge.async_video_report()
    # What the relay sent and received, and that go2rtc opened it.
    assert "offer: audio sendonly PCMU, video sendonly H264, setup actpass, " in report
    assert ", setup active, " in report
    assert report.endswith("; encryption opened by go2rtc")


async def test_ingest_without_actpass_is_not_changed(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """An offer that already chose its role is pushed as it is."""
    await bridge.async_ensure_stream()
    offer = JANUS_OFFER.replace("a=setup:actpass", "a=setup:active")
    answer = await bridge.async_ingest(offer, dtls_client=True)
    _, sent = go2rtc.ingests[0]
    assert sent.count("a=setup:active\r\n") == 2
    assert "a=setup:passive" in answer
    assert "encryption opened" not in await bridge.async_video_report()


async def test_ingest_refused(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """A missing stream (404) is an error."""
    with pytest.raises(Go2RtcError):
        await bridge.async_ingest(JANUS_OFFER)


async def test_wait_video(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """Video is detected from the producer receivers."""
    await bridge.async_ensure_stream()
    assert not await bridge.async_video_flowing()
    await bridge.async_ingest(JANUS_OFFER)
    await bridge.async_wait_video(1)
    go2rtc.video = False
    with pytest.raises(Go2RtcError) as err:
        await bridge.async_wait_video(0.3, interval=0.05)
    # The error says how far the session got, without any address.
    message = str(err.value)
    assert message.startswith(
        "No video received (pushed session: no track, 0 bytes received; "
    )
    # What the session did meanwhile: still there, and its path was found.
    assert re.search(
        r"; seen from 0\.\d s, path udp prflx ipv4 private by 0\.\d s; "
        r"answered \d\.\d s ago; offer: ",
        message,
    ), message
    # What the offer and the answer held: media, codecs, candidates.
    assert message.endswith(
        "offer: audio sendonly PCMU, video sendonly H264, setup actpass, ice-lite, "
        "2 udp host ipv4 private; answer: audio recvonly, video recvonly, "
        "setup passive, 1 udp host ipv4 private)"
    ), message
    assert "198.51.100" not in message
    assert "192.0.2" not in message


async def test_wait_video_session_that_left(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """go2rtc forgets a session whose connection ended: the error keeps its trace."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    go2rtc.video = False
    wait = asyncio.ensure_future(bridge.async_wait_video(0.6, interval=0.05))
    await asyncio.sleep(0.2)
    go2rtc.pushed.discard(bridge.stream)
    with pytest.raises(Go2RtcError) as err:
        await wait
    message = str(err.value)
    assert re.search(
        r"\(no pushed session; seen from 0\.\d s to 0\.\d s with no track, "
        r"0 bytes received, path udp prflx ipv4 private by 0\.\d s; answered ",
        message,
    ), message
    assert "198.51.100" not in message


async def test_wait_video_session_without_path(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """A session that never reached its peer is told apart."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    go2rtc.video = False
    go2rtc.pushed_protocol = "http"
    go2rtc.pushed_remote = ""
    with pytest.raises(Go2RtcError, match=r"seen from 0\.\d s, no path found; "):
        await bridge.async_wait_video(0.2, interval=0.05)


@pytest.mark.parametrize(
    ("producer", "expected"),
    [
        ({"protocol": "http"}, None),
        ({}, None),
        (
            {"protocol": "http+udp", "remote_addr": "198.51.100.1:20000 prflx"},
            "udp prflx ipv4 private",
        ),
        (
            {
                "protocol": "http+tcp",
                "remote_addr": "198.51.100.1:20000 relay 198.51.100.2:3478",
            },
            "tcp relay ipv4 private",
        ),
        # The class of the address (family, reach), never the address.
        (
            {"protocol": "http+udp", "remote_addr": "[2001:db8::1]:20000 host"},
            "udp host ipv6 private",
        ),
        (
            {"protocol": "http+udp", "remote_addr": "peer.local:20000 host"},
            "udp host name",
        ),
        # Never anything else than the known words: no address can slip in.
        ({"protocol": "http+udp", "remote_addr": "198.51.100.1:20000"}, "udp"),
        ({"protocol": "http+198.51.100.1", "remote_addr": "a 198.51.100.1"}, "unknown"),
    ],
)
def test_session_path(producer: dict, expected: str | None) -> None:
    """The path of a session is its transport and candidate type only."""
    assert _session_path(producer) == expected


async def test_wait_video_without_session(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """Without any offer pushed, the error says so."""
    await bridge.async_ensure_stream()
    with pytest.raises(
        Go2RtcError, match=r"no pushed session; never seen; no offer pushed"
    ):
        await bridge.async_wait_video(0.1, interval=0.05)


async def test_reset_forgets_the_pushed_offer(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """The offer of a previous session is not reported for the next one."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    await bridge.async_reset_stream()
    assert (await bridge.async_video_report()).endswith("; no offer pushed")


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (None, "stream missing"),
        ({"producers": [{"url": PLACEHOLDER_SOURCE}]}, "no pushed session"),
        (
            {
                "producers": [
                    {"url": PLACEHOLDER_SOURCE},
                    {
                        "format_name": "webrtc",
                        "bytes_recv": 0,
                        "receivers": [],
                    },
                ]
            },
            "pushed session: no track, 0 bytes received",
        ),
        (
            {
                "producers": [
                    {
                        "format_name": "webrtc",
                        "receivers": [
                            {"codec": {"codec_type": "audio"}, "packets": 50},
                            {"codec": {"codec_type": "video"}},
                        ],
                    }
                ]
            },
            "pushed session: audio 50 packets, video 0 packets, 0 bytes received",
        ),
    ],
)
def test_pushed_summary(info: dict | None, expected: str) -> None:
    """The stream state is summarized without addresses."""
    assert _pushed_summary(info) == expected


def test_sdp_summary() -> None:
    """Media, codecs, encryption role and candidates, never an address."""
    assert (
        _sdp_summary(JANUS_OFFER)
        == "audio sendonly PCMU, video sendonly H264, setup actpass, ice-lite, "
        "2 udp host ipv4 private"
    )
    rejected = JANUS_OFFER.replace("m=audio 9 ", "m=audio 0 ")
    assert _sdp_summary(rejected).startswith("audio (rejected) sendonly PCMU, video ")
    assert _sdp_summary("") == "no media, no candidate"
    # go2rtc's offer for the talk path: its role, no candidate (trickled).
    assert _sdp_summary(TALK_OFFER) == (
        "video recvonly H264 VP8, audio recvonly opus PCMU PCMA, "
        "audio sendonly opus PCMU PCMA, setup actpass, no candidate"
    )
    mixed = "\r\n".join(
        [
            "m=video 9 UDP/TLS/RTP/SAVPF 96 97",
            "a=ice-lite",
            "a=setup:active",
            "a=rtpmap:96 H264/90000",
            "a=rtpmap:97 rtx/90000",
            "a=rtpmap:98 not a codec name/90000",
            "a=candidate:1 1 UDP 1 198.51.100.7 1 typ srflx raddr 192.0.2.1 rport 1",
            "a=candidate:2 1 tcp 1 2001:db8::1 9 typ host tcptype passive",
            "a=candidate:3 1 udp 1 peer.local 9 typ host",
            "a=candidate:4 1 udp 1 198.51.100.8 1 typ srflx",
            "a=candidate:5 1 udp 1 fe80::1 9 typ host",
            "a=candidate:6 1 udp 1 127.0.0.1 9 typ host",
            "a=candidate:broken",
        ]
    )
    assert _sdp_summary(mixed) == (
        "video H264, setup active, ice-lite, 1 tcp host ipv6 private + "
        "1 udp host ipv4 loopback + 1 udp host ipv6 link-local + 1 udp host name + "
        "2 udp srflx ipv4 private + 1 unknown"
    )


def test_public_address_class(monkeypatch: pytest.MonkeyPatch) -> None:
    """A routable address is told "public" (tests only hold documentation ones)."""
    routable = SimpleNamespace(
        is_loopback=False, is_link_local=False, is_global=True, version=4
    )
    monkeypatch.setattr(
        "custom_components.aiphone_jo.go2rtc.ipaddress.ip_address",
        lambda address: routable,
    )
    assert _address_class("198.51.100.1") == "ipv4 public"


async def test_watch_reports_a_slow_go2rtc(
    bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc
) -> None:
    """Slow answers of go2rtc are told: the machine may be struggling."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    info = await bridge._streams()
    watch = bridge.watch()
    watch.note(info, took=0.2)
    assert "slow" not in watch.summary()
    watch.note(info, took=2.34)
    assert watch.summary().endswith(", go2rtc slow to answer (up to 2.3 s)")
    # A sleep that woke up late: Home Assistant itself is busy.
    watch.slept(0.25, 0.3)
    assert "busy" not in watch.summary()
    watch.slept(0.25, 1.5)
    assert watch.summary().endswith(", Home Assistant busy (woke up 1.2 s late)")
    data = watch.as_dict()
    assert data == {
        "polls": 2,
        "slowest_poll_s": 2.34,
        "loop_lag_s": 1.25,
        # The same state twice is kept once.
        "timeline": [data["timeline"][0]],
        "seen_s": data["seen_s"],
        "path": "udp prflx ipv4 private",
        "path_s": data["path_s"],
        # The video track reached go2rtc: media came.
        "media_s": data["path_s"],
    }
    assert watch.media
    assert re.fullmatch(r"0\.\d s udp prflx ipv4 private, video", data["timeline"][0])


async def test_watch_media(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """Media is any track or byte received: a session without both got nothing."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    go2rtc.video = False
    watch = bridge.watch()
    watch.note(await bridge._streams())
    assert not watch.media
    assert "media_s" not in watch.as_dict()
    # Audio only, then bytes without any track: media both times.
    for producer in (
        {"receivers": [{"codec": {"codec_type": "audio"}, "packets": 3}]},
        {"receivers": [], "bytes_recv": 120},
    ):
        watch = bridge.watch()
        watch.note({"producers": [{"format_name": "webrtc", **producer}]})
        assert watch.media
        assert watch.as_dict()["media_s"] >= 0


async def test_watch_timeline(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """Each change of the stream state is kept with its time, nothing else."""
    await bridge.async_ensure_stream()
    watch = bridge.watch()
    watch.note(await bridge._streams())
    await bridge.async_ingest(JANUS_OFFER)
    go2rtc.video = False
    go2rtc.pushed_protocol, go2rtc.pushed_remote = "http", ""
    watch.note(await bridge._streams())
    go2rtc.pushed_protocol, go2rtc.pushed_remote = "http+udp", "192.0.2.1:9 host"
    watch.note(await bridge._streams())
    watch.note(await bridge._streams())
    go2rtc.pushed.discard(bridge.stream)
    watch.note(await bridge._streams())
    watch.note(None)
    steps = [step.split(" s ", 1)[1] for step in watch.as_dict()["timeline"]]
    assert steps == [
        "no pushed session",
        "no path, no track",
        "udp host ipv4 private, no track",
        "no pushed session",
        "stream missing",
    ]
    for _ in range(30):
        watch.note(None)
        watch.note(await bridge._streams())
    assert len(watch.as_dict()["timeline"]) == 20


async def test_newest_video(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """After a renewal, only the last pushed session tells if video is back."""
    await bridge.async_ensure_stream()
    assert not await bridge.async_newest_video()
    await bridge.async_ingest(JANUS_OFFER)
    assert await bridge.async_newest_video()
    go2rtc.video = False
    assert not await bridge.async_newest_video()


async def test_describe(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """The diagnostics describe go2rtc and the streams, without any address."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    viewer = await bridge.async_open_viewer(lambda message: None)
    await until(lambda: go2rtc.viewers_open == 1)
    assert await bridge.async_viewers_state() == "1 viewer(s): video 25 packets"
    described = await bridge.async_describe()
    await viewer.async_close()
    assert described == {
        "managed_by_home_assistant": True,
        "version": "1.9.15",
        "rtsp": True,
        "streams": {
            "session": {
                "pushed": "pushed session: video 10 packets, 0 bytes received",
                "viewers": "1 viewer(s): video 25 packets",
            },
            "relay": None,
            "call": None,
            "ring": None,
        },
    }
    assert "127.0.0.1" not in str(described)
    await until(lambda: go2rtc.viewers_open == 0)
    assert await bridge.async_viewers_state() == "no viewer"
    await go2rtc.stop()
    assert (await bridge.async_describe())["error"] == "Go2RtcError"
    assert (await bridge.async_viewers_state()).startswith("unknown (")


async def test_frame(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """An empty frame (no producer) is an error."""
    await bridge.async_ensure_stream()
    with pytest.raises(Go2RtcError, match="empty response"):
        await bridge.async_frame()
    await bridge.async_ingest(JANUS_OFFER)
    assert await bridge.async_frame() == JPEG


async def test_frame_retried(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """A failed image (no key frame yet) is requested again."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    go2rtc.frame_failures = [(500, b"no keyframe"), (200, b"")]
    assert await bridge.async_frame() == JPEG
    assert len(go2rtc.frames) == 3


async def test_frame_error_detail(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """The error keeps go2rtc's reason, on one short line."""
    await bridge.async_ensure_stream()
    await bridge.async_ingest(JANUS_OFFER)
    go2rtc.frame_failures = [(500, b"exec: wrong\n  output " + b"x" * 300)] * 3
    with pytest.raises(Go2RtcError) as err:
        await bridge.async_frame()
    message = str(err.value)
    assert message.startswith("No image: HTTP 500 exec: wrong output xxx")
    assert message.endswith("(after 3 attempts)")
    assert len(message) < 180
    assert len(go2rtc.frames) == 3


async def test_viewer(bridge: Go2RtcBridge, go2rtc: FakeGo2Rtc) -> None:
    """Viewer signaling goes through the WebSocket API."""
    received: list[dict] = []
    viewer = await bridge.async_open_viewer(received.append)
    await viewer.async_send("webrtc/offer", "v=0 browser-offer")
    await viewer.async_send("webrtc/candidate", "candidate:browser")
    await until(lambda: len(received) == 2)
    assert received == [
        {"type": "webrtc/answer", "value": VIEWER_ANSWER},
        {"type": "webrtc/candidate", "value": VIEWER_CANDIDATE},
    ]
    assert go2rtc.viewer_messages == [
        {"type": "webrtc/offer", "value": "v=0 browser-offer"},
        {"type": "webrtc/candidate", "value": "candidate:browser"},
    ]
    await viewer.async_close()
    await until(lambda: go2rtc.viewers_open == 0)


async def test_unreachable_viewer(hass: HomeAssistant, socket_enabled: None) -> None:
    """An unreachable server raises Go2RtcError for viewers."""
    server = Go2RtcServer("http://127.0.0.1:9/", aiohttp.ClientSession())
    try:
        with pytest.raises(Go2RtcError):
            await Go2RtcBridge(server, "x").async_open_viewer(lambda _: None)
    finally:
        await server.session.close()
