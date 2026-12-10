"""Bridge tests against a real go2rtc server (set GO2RTC_URL to run them).

A local WebRTC peer plays the relay: it sends audio (PCMU) and video (H264)
with an offer shaped like the relay's (named mids, sdes:mid extension). The
continuous live view also needs ffmpeg on the go2rtc host.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import re
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
import pytest

from custom_components.aiphone_jo.go2rtc import (
    PLACEHOLDER_SOURCE,
    Go2RtcBridge,
    Go2RtcError,
    Go2RtcServer,
)
from custom_components.aiphone_jo.talk import TalkPath, TalkServer

aiortc = pytest.importorskip("aiortc")
from aiortc import RTCPeerConnection, RTCRtpSender, RTCSessionDescription  # noqa: E402
from aiortc.mediastreams import (  # noqa: E402
    AudioStreamTrack,
    MediaStreamTrack,
    VideoStreamTrack,
)

GO2RTC_URL = os.environ.get("GO2RTC_URL")
pytestmark = pytest.mark.skipif(not GO2RTC_URL, reason="GO2RTC_URL is not set")


@pytest.fixture(autouse=True, scope="session")
def mock_network() -> None:
    """Use the real network interfaces: the local peer needs ICE candidates."""


def _as_relay_offer(sdp: str) -> str:
    """Rename numeric mids to the relay's names."""
    sdp = re.sub(r"^a=mid:0\r?$", "a=mid:audio\r", sdp, flags=re.M)
    sdp = re.sub(r"^a=mid:1\r?$", "a=mid:video\r", sdp, flags=re.M)
    return sdp.replace("a=group:BUNDLE 0 1", "a=group:BUNDLE audio video")


def _as_local_answer(sdp: str) -> str:
    sdp = re.sub(r"^a=mid:audio\r?$", "a=mid:0\r", sdp, flags=re.M)
    sdp = re.sub(r"^a=mid:video\r?$", "a=mid:1\r", sdp, flags=re.M)
    return sdp.replace("a=group:BUNDLE audio video", "a=group:BUNDLE 0 1")


def _codecs(kind: str, mime: str) -> list[Any]:
    return [c for c in RTCRtpSender.getCapabilities(kind).codecs if c.mimeType == mime]


async def _gathered(pc: RTCPeerConnection) -> str:
    await pc.setLocalDescription(await pc.createOffer())
    while True:
        if pc.iceGatheringState == "complete":
            return pc.localDescription.sdp
        await asyncio.sleep(0.05)


class _SilentVideoTrack(MediaStreamTrack):
    """Video track that never gives a frame: a session connects, without video."""

    kind = "video"

    async def recv(self) -> Any:
        await asyncio.Future()


async def _relay_offer(
    audio_direction: str = "sendonly", video: MediaStreamTrack | None = None
) -> tuple[RTCPeerConnection, str]:
    """Peer sending audio and video, with its offer shaped like the relay's."""
    pc = RTCPeerConnection()
    audio = pc.addTransceiver(AudioStreamTrack(), direction=audio_direction)
    sender = pc.addTransceiver(video or VideoStreamTrack(), direction="sendonly")
    audio.setCodecPreferences(_codecs("audio", "audio/PCMU"))
    sender.setCodecPreferences(_codecs("video", "video/H264"))
    offer = _as_relay_offer(await _gathered(pc))
    assert "a=mid:audio" in offer
    assert "sdes:mid" in offer
    return pc, offer


async def _relay(
    bridge: Go2RtcBridge,
    stream: str | None = None,
    audio_direction: str = "sendonly",
    video: MediaStreamTrack | None = None,
    ice_lite: bool = False,
) -> RTCPeerConnection:
    """Push a session into the stream like the relay does.

    With ``ice_lite``, the offer says ``a=ice-lite`` like the relay's: go2rtc
    then answers that it waits for the peer to open the encryption.
    """
    pc, offer = await _relay_offer(audio_direction, video)
    if ice_lite:
        offer = offer.replace("\r\nm=", "\r\na=ice-lite\r\nm=", 1)
        assert "a=ice-lite" in offer
    assert "a=setup:actpass" in offer
    answer = await bridge.async_ingest(offer, stream)
    assert "a=mid:audio" in answer
    assert "a=inactive" not in answer
    await pc.setRemoteDescription(
        RTCSessionDescription(_as_local_answer(answer), "answer")
    )
    return pc


@asynccontextmanager
async def _viewer(
    bridge: Go2RtcBridge, stream: str | None = None, microphone: bool = False
) -> AsyncIterator[dict[str, list[float]]]:
    """Viewer connected through the WebSocket API; yields frame arrival times.

    With ``microphone``, the peer is set up like Home Assistant's frontend
    with two-way audio: a sendrecv audio transceiver, then video.
    """
    pc = RTCPeerConnection()
    if microphone:
        pc.addTransceiver(AudioStreamTrack(), direction="sendrecv")
        pc.addTransceiver("video", direction="recvonly")
    else:
        pc.addTransceiver("video", direction="recvonly")
        pc.addTransceiver("audio", direction="recvonly")
    received: dict[str, list[float]] = {"video": [], "audio": []}
    readers: list[asyncio.Future[None]] = []
    answered: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    @pc.on("track")
    def on_track(track: Any) -> None:
        async def read() -> None:
            while True:
                try:
                    await track.recv()
                except Exception:
                    return
                received[track.kind].append(time.monotonic())

        readers.append(asyncio.ensure_future(read()))

    def on_message(message: dict[str, Any]) -> None:
        if message.get("type") == "webrtc/answer" and not answered.done():
            answered.set_result(message["value"])

    viewer = await bridge.async_open_viewer(on_message, stream)
    try:
        await viewer.async_send("webrtc/offer", await _gathered(pc))
        answer = await asyncio.wait_for(answered, 10)
        await pc.setRemoteDescription(RTCSessionDescription(answer, "answer"))
        yield received
    finally:
        await viewer.async_close()
        await pc.close()
        for reader in readers:
            reader.cancel()


async def _watch(bridge: Go2RtcBridge, seconds: float = 3) -> dict[str, int]:
    """Count the frames a viewer receives during ``seconds``."""
    async with _viewer(bridge) as received:
        await asyncio.sleep(seconds)
    return {kind: len(times) for kind, times in received.items()}


async def _frames_after(
    received: dict[str, list[float]], since: float, limit: float, count: int = 30
) -> float:
    """Wait for ``count`` video frames after ``since``; return the first one's time."""
    async with asyncio.timeout(limit):
        while True:
            after = [t for t in received["video"] if t > since]
            if len(after) >= count:
                return after[0]
            await asyncio.sleep(0.1)


@pytest.fixture
async def bridge(socket_enabled: None) -> Any:
    """Bridge on the real server, with a unique stream."""
    assert GO2RTC_URL
    session = aiohttp.ClientSession()
    server = Go2RtcServer(GO2RTC_URL, session)
    bridge = Go2RtcBridge(server, f"aiphone_jo_test_{os.getpid()}")
    yield bridge
    # A session left in the stream (one that never connected stays 30 seconds)
    # would take the viewers of the next test: go2rtc serves them from the
    # first session it lists.
    with contextlib.suppress(Go2RtcError):
        await bridge.async_delete_stream(bridge.stream)
    await session.close()


async def test_relay_session_through_go2rtc(bridge: Go2RtcBridge) -> None:
    """Placeholder stream, pushed session, viewer and still image."""
    await bridge.async_ensure_stream()
    streams = await bridge._streams()
    assert streams is not None
    assert [p.get("url") for p in streams["producers"]] == [PLACEHOLDER_SOURCE]

    relay = await _relay(bridge)
    try:
        await bridge.async_wait_video(15)
        # The report reads go2rtc's real stream description.
        report = await bridge.async_video_report()
        assert report.startswith("pushed session: "), report
        assert "video " in report, report
        # The offer and the answer, with what go2rtc really answers.
        assert "; offer: audio sendonly PCMU, video sendonly H264, " in report, report
        assert re.search(
            r"; answer: audio recvonly [\w ]+, video recvonly [\w ]+, ", report
        ), report
        assert not re.search(r"\d+\.\d+\.\d+\.\d+", report), report
        assert await bridge.async_newest_video()
        # go2rtc's real description of itself, of the stream and of a viewer.
        async with _viewer(bridge) as frames:
            await _frames_after(frames, 0, 10, count=5)
            viewers = await bridge.async_viewers_state()
            described = await bridge.async_describe()
        assert re.fullmatch(
            r"1 viewer\(s\): (audio \d+ packets, )?video [1-9]\d* packets", viewers
        ), viewers
        assert re.fullmatch(r"[\w.+-]+", described["version"]), described
        session = described["streams"]["session"]
        assert session["pushed"].startswith("pushed session: "), described
        assert session["viewers"].startswith("1 viewer(s): "), described
        assert not re.search(r"\d+\.\d+\.\d+\.\d+", str(described)), described
        received = await _watch(bridge)
        assert received["video"] > 0
        assert received["audio"] > 0
        if shutil.which("ffmpeg"):
            image = await bridge.async_frame()
            assert image.startswith(b"\xff\xd8")
    finally:
        await relay.close()


async def test_ice_lite_offer(bridge: Go2RtcBridge) -> None:
    """Video flows from an ice-lite offer like the relay's.

    go2rtc answers ``passive``: it waits for the relay to open the encryption.
    """
    await bridge.async_reset_stream()
    relay = await _relay(bridge, ice_lite=True)
    try:
        await bridge.async_wait_video(15)
        report = await bridge.async_video_report()
        assert re.search(r"; answer: [^;]*setup passive", report), report
        assert (await _watch(bridge, 2))["video"] > 0
    finally:
        await relay.close()


async def test_report_of_a_session_that_left(bridge: Go2RtcBridge) -> None:
    """go2rtc forgets a session whose peer left; the error keeps its trace.

    The session connects but sends no video, then its peer closes it, like a
    relay that gives up: go2rtc lists it no more when the wait ends.
    """
    await bridge.async_reset_stream()
    relay = await _relay(bridge, video=_SilentVideoTrack())
    wait = asyncio.ensure_future(bridge.async_wait_video(16))
    try:
        await asyncio.sleep(3)
    finally:
        await relay.close()
    with pytest.raises(Go2RtcError) as err:
        await wait
    message = str(err.value)
    assert "(no pushed session; seen from " in message, message
    assert re.search(
        r" to \d+\.\d s with .+, path (udp|tcp) \w+ ipv\d [\w-]+ by \d+\.\d s; "
        r"answered ",
        message,
    ), message
    # No address of the peer, only its transport and candidate type.
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", message), message


async def test_report_of_a_session_without_path(bridge: Go2RtcBridge) -> None:
    """A session that never reaches its peer is still listed after 20 seconds.

    go2rtc only gives up on it after 30 seconds, past the integration's
    video timeout: "no pushed session" in the error therefore means that a
    connected session ended, not that the peer could not be reached.
    """
    await bridge.async_reset_stream()
    pc, offer = await _relay_offer()
    await pc.close()
    # A peer nobody answers for (documentation address, RFC 5737).
    unreachable = "a=candidate:1 1 udp 2130706431 192.0.2.1 50000 typ host"
    offer = re.sub(r"^a=candidate:.*$", unreachable, offer, flags=re.M)
    await bridge.async_ingest(offer)
    with pytest.raises(Go2RtcError) as err:
        await bridge.async_wait_video(21)
    message = str(err.value)
    assert "(pushed session: no track" in message, message
    assert re.search(r"; seen from \d+\.\d s, no path found; answered ", message), (
        message
    )


async def test_next_session_on_same_stream(bridge: Go2RtcBridge) -> None:
    """A new session can be pushed into the same stream for new viewers."""
    await bridge.async_ensure_stream()
    for _ in range(2):
        relay = await _relay(bridge)
        try:
            await bridge.async_wait_video(15)
            assert (await _watch(bridge, 2))["video"] > 0
        finally:
            await relay.close()
        await asyncio.sleep(1)


async def test_relay_lists_no_video_without_a_viewer(bridge: Go2RtcBridge) -> None:
    """go2rtc only feeds the relay while a viewer reads it.

    Without one, the relay lists no session although the stream it relays
    receives video: waiting for the relay's video fails, with the message of
    the images asked while a session was kept without a viewer (#60).
    """
    assert await bridge.async_relay_supported()
    await bridge.async_ensure_stream()
    await bridge.async_ensure_relay()
    relay = await _relay(bridge)
    try:
        await bridge.async_wait_video(15)
        with pytest.raises(Go2RtcError) as err:
            await bridge.async_wait_video(3, stream=bridge.relay)
        message = str(err.value)
        assert message.startswith("No video received (no pushed session; never seen")
        assert message.endswith("; no offer pushed)"), message
    finally:
        await relay.close()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
async def test_reset_stream_drops_the_previous_session(bridge: Go2RtcBridge) -> None:
    """Emptying the stream drops a session still pushing; the next one works (#45).

    The relay keeps the station's video flowing for a few seconds after the
    session ended: the first session keeps pushing while the stream is reset.
    """
    assert await bridge.async_relay_supported()
    await bridge.async_ensure_stream()
    await bridge.async_ensure_relay()
    first = await _relay(bridge)
    second = None
    try:
        await bridge.async_wait_video(15)
        await bridge.async_reset_stream()
        streams = await bridge._streams()
        assert streams is not None
        assert [p.get("url") for p in streams["producers"]] == [PLACEHOLDER_SOURCE]
        assert not await bridge.async_video_flowing()

        second = await _relay(bridge)
        await bridge.async_wait_video(15)
        image = await bridge.async_frame()
        assert image.startswith(b"\xff\xd8")
        async with _viewer(bridge, bridge.relay) as received:
            await _frames_after(received, 0, 30)
    finally:
        await first.close()
        if second is not None:
            await second.close()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
async def test_relay_keeps_viewers_across_sessions(bridge: Go2RtcBridge) -> None:
    """A relay viewer keeps receiving when the next session replaces the first."""
    assert await bridge.async_relay_supported()
    await bridge.async_ensure_stream()
    await bridge.async_ensure_relay()
    relay = await _relay(bridge)
    try:
        await bridge.async_wait_video(15)
        async with _viewer(bridge, bridge.relay) as received:
            await _frames_after(received, 0, 20)
            assert received["audio"]
            image = await bridge.async_frame(bridge.relay)
            assert image.startswith(b"\xff\xd8")

            # The station ends the session; the next one is pushed shortly after.
            await relay.close()
            ended = time.monotonic()
            await asyncio.sleep(1)
            relay = await _relay(bridge)
            await _frames_after(received, ended + 0.5, 30)
            audio = len(received["audio"])
            await asyncio.sleep(1)
            assert len(received["audio"]) > audio
        video = [t for t in received["video"] if t > ended - 1]
        gap = max(b - a for a, b in itertools.pairwise(video))
        print(f"longest video gap across the renewal: {gap:.1f} s")
    finally:
        await relay.close()


async def _received_audio(bridge: Go2RtcBridge, stream: str) -> int:
    """Audio packets received by the stream's pushed producers."""
    info = await bridge._streams(stream)
    return sum(
        receiver.get("packets") or 0
        for producer in (info or {}).get("producers") or []
        for receiver in producer.get("receivers") or []
        if (receiver.get("codec") or {}).get("codec_type") == "audio"
    )


async def test_talk_path_through_go2rtc(bridge: Go2RtcBridge) -> None:
    """The browser's microphone reaches the station through the talk path.

    go2rtc plays the station's side of the talk path: the section sent to the
    station is pushed into another stream, whose answer is returned.
    """
    station = f"{bridge.stream}_station"
    server = TalkServer()
    await server.async_start()
    talk = TalkPath(server, bridge, bridge.call_stream)
    offers: list[str] = []

    async def send_offer(offer: str) -> str:
        offers.append(offer)
        status, body = await bridge._request(
            "POST", bridge._url("api/webrtc", dst=station), data=offer
        )
        assert status == 201, body
        return body.decode()

    await bridge.async_create_stream(station, PLACEHOLDER_SOURCE)
    await bridge.async_create_stream(
        bridge.call_stream, PLACEHOLDER_SOURCE, talk.source
    )
    # A call session offers its audio sendrecv.
    call = await _relay(bridge, bridge.call_stream, audio_direction="sendrecv")
    try:
        await bridge.async_wait_video(15, stream=bridge.call_stream)
        await talk.async_talk(send_offer)
        [offer] = offers
        assert offer.count("m=") == 1
        assert "a=sendonly" in offer
        assert "PCMU/8000" in offer
        assert "opus" not in offer
        assert "a=candidate:" in offer
        async with asyncio.timeout(15):
            while True:
                if talk.connected:
                    break
                await asyncio.sleep(0.2)

        async with _viewer(bridge, bridge.call_stream, microphone=True) as received:
            async with asyncio.timeout(15):
                while True:
                    if await _received_audio(bridge, station) >= 50:
                        break
                    await asyncio.sleep(0.2)
            await asyncio.sleep(1)
            # The viewer still sees and hears the call.
            assert received["video"]
            assert received["audio"]
        assert len(offers) == 1
    finally:
        await call.close()
        await talk.async_close()
        await server.async_stop()
        for name in (bridge.call_stream, station):
            await bridge.async_delete_stream(name)
