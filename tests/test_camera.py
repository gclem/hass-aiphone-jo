"""Tests for the camera: still images and WebRTC live view through go2rtc."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aiphone_jo.const import (
    CONF_IMAGE_REFRESH,
    CONF_PACKET_PROBE,
    CONF_STATION,
    DOMAIN,
)
from custom_components.aiphone_jo.journal import SESSION_KEYS, VIEWER_KEYS
from custom_components.aiphone_jo.media import (
    CAMERA_BUSY,
    LIVE_ENDED,
    LIVE_STOPPED,
    STATION_BUSY,
    CameraActivity,
)
from custom_components.aiphone_jo.probe import PacketProbe, ProbeUnavailable
from custom_components.aiphone_jo.vendor.aiphone_jo import (
    AiphoneJoError,
    MessageEvent,
    Output,
    PublisherError,
    SessionEndedBy,
    SessionEndedEvent,
    SessionRecord,
    SessionRecordEvent,
    SessionStatus,
    StationBusyError,
)

from .conftest import ClientHolder, FakeClient, until
from .fake_go2rtc import JPEG, VIEWER_ANSWER, VIEWER_CANDIDATE, FakeGo2Rtc
from .fake_wire import HOME4, RELAY4, RTP, Wire, handshake, record, stun, udp4

CAMERA = "camera.aiphone_jo_1mdw_camera"
BACK_CAMERA = "camera.aiphone_jo_1mdw_back_camera"
FRONT_CAMERA = "camera.aiphone_jo_1mdw_front_camera"
ACTION_1 = "button.aiphone_jo_1mdw_action_1"
ACTION_2 = "button.aiphone_jo_1mdw_action_2"


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Detect the end of sessions quickly."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.SESSION_POLL", 0.02)
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIDEO_TIMEOUT", 0.5)
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIEWER_GRACE", 0.05)
    monkeypatch.setattr("custom_components.aiphone_jo.media.LIVE_BUSY_DELAY", 0.01)


@pytest.fixture
async def camera_entry(
    hass: HomeAssistant,
    go2rtc: FakeGo2Rtc,
    config_entry: MockConfigEntry,
    client_holder: ClientHolder,
) -> MockConfigEntry:
    """Loaded entry with go2rtc available."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


def _client(holder: ClientHolder) -> FakeClient:
    assert holder.client is not None
    return holder.client


def _age_cache(entry: MockConfigEntry, seconds: float, station: int = 101) -> None:
    images = entry.runtime_data.media._images
    image, at = images[station]
    images[station] = (image, at - seconds)


async def _image(hass: HomeAssistant, entity_id: str = CAMERA) -> bytes:
    return (await async_get_image(hass, entity_id)).content


async def _settle(hass: HomeAssistant) -> None:
    """Let the background image refreshes finish."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_capabilities(
    hass: HomeAssistant, camera_entry: MockConfigEntry, hass_ws_client: Any
) -> None:
    """The camera offers a native WebRTC live view."""
    assert hass.states.get(CAMERA).state != STATE_UNAVAILABLE
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "camera/capabilities", "entity_id": CAMERA})
    response = await client.receive_json()
    assert response["result"] == {"frontend_stream_types": ["web_rtc"]}


async def test_image_opens_short_session(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """An image opens one session, reads a frame from go2rtc, then closes it."""
    client = _client(client_holder)
    assert await _image(hass) == JPEG
    live = client.lives[0]
    assert live.terminal == 101
    # Renewable, so that a viewer arriving meanwhile can keep it.
    assert live.renew is True
    assert live.exited.is_set()
    assert live.answer is not None
    assert "a=mid:audio" in live.answer
    stream = f"aiphone_jo_{camera_entry.entry_id}"
    assert go2rtc.frames == [stream]
    assert [name for name, _ in go2rtc.ingests] == [stream]
    assert [name for name, _ in go2rtc.puts] == [stream, f"{stream}_live"]
    assert go2rtc.streams[f"{stream}_live"][0].startswith(f"ffmpeg:{stream}#")


async def test_image_cached_for_refresh_interval(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """At most one session per refresh interval (30 s by default)."""
    client = _client(client_holder)
    await _image(hass)
    _age_cache(camera_entry, 29)
    await _image(hass)
    assert len(client.lives) == 1
    _age_cache(camera_entry, 2)
    await _image(hass)
    await _settle(hass)
    assert len(client.lives) == 2


async def test_refresh_interval_and_station_options(
    hass: HomeAssistant,
    go2rtc: FakeGo2Rtc,
    config_entry: MockConfigEntry,
    client_holder: ClientHolder,
) -> None:
    """The interval and the station of the Camera entity come from the options."""
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_STATION: 102, CONF_IMAGE_REFRESH: 120}
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    client = _client(client_holder)
    await _image(hass)
    assert client.lives[0].terminal == 102
    _age_cache(config_entry, 100, 102)
    await _image(hass)
    assert len(client.lives) == 1
    _age_cache(config_entry, 21, 102)
    await _image(hass)
    await _settle(hass)
    assert len(client.lives) == 2
    await _image(hass, FRONT_CAMERA)
    assert client.lives[2].terminal == 101


async def test_one_camera_per_station(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """Each entrance station has its own camera; Camera shows the preferred one."""
    registry = er.async_get(hass)
    unique_id = camera_entry.unique_id
    assert registry.async_get(CAMERA).unique_id == f"{unique_id}_camera"
    assert registry.async_get(BACK_CAMERA).unique_id == f"{unique_id}_camera_102"
    assert hass.states.get(CAMERA).attributes["station"] == "Front"
    back = hass.states.get(BACK_CAMERA)
    assert back.attributes["station"] == "Back"
    assert back.attributes["friendly_name"] == "Aiphone JO-1MDW Back camera"
    client = _client(client_holder)
    assert await _image(hass, BACK_CAMERA) == JPEG
    assert await _image(hass) == JPEG
    assert [live.terminal for live in client.lives] == [102, 101]
    # Each station has its own cached image.
    assert await _image(hass, BACK_CAMERA) == JPEG
    assert len(client.lives) == 2


async def test_station_option_moves_the_camera_entity(
    hass: HomeAssistant, camera_entry: MockConfigEntry
) -> None:
    """Choosing another station keeps the Camera entity, which follows it."""
    hass.config_entries.async_update_entry(camera_entry, options={CONF_STATION: 102})
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    unique_id = camera_entry.unique_id
    cameras = {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, camera_entry.entry_id)
        if entity.domain == "camera"
    }
    assert cameras == {
        f"{unique_id}_camera": CAMERA,
        f"{unique_id}_camera_101": FRONT_CAMERA,
    }
    assert hass.states.get(CAMERA).attributes["station"] == "Back"


async def test_image_never_from_the_previous_session(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """Each camera shows its own station, not the previous station's video (#45).

    go2rtc keeps an ended session's video in the stream for a few seconds, and
    the next session starts sooner: the stream is emptied before each session.
    """
    client = _client(client_holder)
    go2rtc.frame_per_session = True
    front = await _image(hass)
    back = await _image(hass, BACK_CAMERA)
    assert [live.terminal for live in client.lives] == [101, 102]
    assert front == b"\xff\xd8session-1\xff\xd9"
    assert back == b"\xff\xd8session-2\xff\xd9"


async def test_images_one_session_at_a_time(
    hass: HomeAssistant,
    go2rtc: FakeGo2Rtc,
    config_entry: MockConfigEntry,
    client_holder: ClientHolder,
) -> None:
    """Images of both cameras requested together open one session after the other."""
    overlaps: list[int | None] = []

    def watch(client: FakeClient) -> None:
        live_monitor = client.live_monitor

        def checked(*args: Any, **kwargs: Any) -> Any:
            if not all(live.exited.is_set() for live in client.lives):
                overlaps.append(args[1])
            return live_monitor(*args, **kwargs)

        client.live_monitor = checked

    client_holder.setup = watch
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    images = await asyncio.gather(_image(hass), _image(hass, BACK_CAMERA))
    assert images == [JPEG, JPEG]
    client = _client(client_holder)
    assert sorted(live.terminal for live in client.lives) == [101, 102]
    assert all(live.exited.is_set() for live in client.lives)
    assert overlaps == []


async def test_errors_keep_last_image(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    go2rtc: FakeGo2Rtc,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failures return the last image and are logged once."""
    await _image(hass)
    go2rtc.frame = b""
    caplog.set_level(logging.WARNING)
    for _ in range(3):
        _age_cache(camera_entry, 31)
        assert await _image(hass) == JPEG
        await _settle(hass)
    warnings = [r for r in caplog.records if "failed" in r.getMessage()]
    assert len(warnings) == 1
    go2rtc.frame = b"\xff\xd8new\xff\xd9"
    _age_cache(camera_entry, 31)
    # The last image at once; the new one for the next request.
    assert await _image(hass) == JPEG
    await _settle(hass)
    assert await _image(hass) == b"\xff\xd8new\xff\xd9"


async def test_no_video(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """Without video from the station, the session is closed and no image shown."""
    go2rtc.video = False
    with pytest.raises(HomeAssistantError):
        await _image(hass)
    assert _client(client_holder).lives[0].exited.is_set()


async def test_session_journal(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """Each session start is kept with its steps, its outcome and its end.

    Problems are reported once per kind of error: the journal still tells
    every session that got no video.
    """
    media = camera_entry.runtime_data.media
    await _image(hass)
    go2rtc.video = False
    for _ in range(2):
        _age_cache(camera_entry, 31)
        assert await _image(hass) == JPEG
        await _settle(hass)
    client = _client(client_holder)
    client.live_errors[101] = StationBusyError("busy", mid="24021", rslt=486)
    _age_cache(camera_entry, 31)
    media._refused.clear()
    assert await _image(hass) == JPEG
    await _settle(hass)

    journal = media.journal
    assert [entry["result"] for entry in journal] == [
        "video",
        "no_video",
        "no_video",
        "failed: StationBusyError",
    ]
    assert {entry["station_id"] for entry in journal} == {101}
    assert {entry["purpose"] for entry in journal} == {"image"}
    # Fields come in the order of the steps.
    for entry in journal:
        assert list(entry) == [key for key in SESSION_KEYS if key in entry]
    done = journal[0]
    assert (
        0
        <= done["request_s"]
        <= done["offer_s"]
        <= done["answer_s"]
        <= done["negotiated_s"]
        <= done["video_s"]
        <= done["image_s"]
        <= done["ended_s"]
    )
    assert done["path"] == "udp prflx ipv4 private"
    assert done["polls"] >= 1
    assert done["negotiations"] == 1
    assert done["end"] == "released"
    failed = journal[1]
    assert "video_s" not in failed and "image_s" not in failed
    assert failed["failed_s"] >= 0.5
    assert failed["end"] == "no_video"
    assert failed["detail"].startswith("No video received (pushed session: no track")
    assert "198.51.100" not in failed["detail"]
    busy = journal[3]
    assert not {"detail", "offer_s", "end", "polls"} & set(busy)
    assert len(camera_entry.runtime_data.health.as_diagnostics()["problems"]) == 2

    # What the camera answered to the image requests, and its last failure.
    images = (await media.async_diagnostics())["images"]["101"]
    assert images["requests"] == 4
    assert (images["fresh"], images["cached"], images["none"]) == (1, 3, 0)
    assert images["last_error"]["error"] == "StationBusyError: busy"
    assert images["cached_bytes"] == len(JPEG)
    assert images["cached_age_s"] >= 31
    assert "last_image_at" in images


# Fictitious session identifier: the station's client id, then the time.
CID = "EXAMPLECLIENT0000000000_20260101120000000000"


def _record(
    status: SessionStatus, station: int = 101, detail: str = "", cid: str = CID
) -> Any:
    at = datetime(2026, 1, 1, 12, tzinfo=UTC)
    return SessionRecordEvent(
        SessionRecord(cid, station, 5, status, at, at, "EXAMPLECOR", detail)
    )


def _message(mid: str, rslt: int | None = None, **fields: Any) -> MessageEvent:
    head: dict[str, Any] = {"MID": mid, "CID": CID, "CLIID": "EXAMPLECLIENT"}
    if rslt is not None:
        head["RSLT"] = rslt
    return MessageEvent("example/topic", {"HEADER": head, "BODY": fields})


async def test_session_signalling_journal(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cloud's signalling of a session is kept, without identifiers.

    A failed session is logged as a warning every time, with its record.
    """
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    client.gate = asyncio.Event()
    go2rtc.video = False
    request = asyncio.ensure_future(_image(hass))
    await until(lambda: len(client.lives) == 1)
    # The library reports the session of this start, then its messages.
    client.emit(_record(SessionStatus.STARTING))
    client.emit(_message("24021", 200))
    client.emit(_record(SessionStatus.ACTIVE))
    # Another session's message, and one of another station: ignored.
    client.emit(_record(SessionStatus.STARTING, station=102, cid="EXAMPLEOTHER_2"))
    other = _message("24021", 200)
    other.message["HEADER"]["CID"] = "EXAMPLEOTHER_1"
    client.emit(other)
    client.gate.set()
    caplog.set_level(logging.WARNING)
    with pytest.raises(HomeAssistantError):
        await request
    client.emit(_message("23003", REASON=16))
    client.emit(SessionEndedEvent(CID, SessionEndedBy.STATION))
    client.emit(_record(SessionStatus.CLOSED, detail="leave 200, disconnect 200"))

    (session,) = media.journal
    assert session["cloud_connected"] is True
    # No message of the cloud was received before this first session.
    assert "cloud_rx_age_s" not in session
    assert "idle_s" not in session
    signals = [signal.split(" s ", 1)[1] for signal in session["signals"]]
    assert signals == [
        "session starting",
        "rx 24021 MONITOR_REP RSLT 200",
        "session active",
        "rx 23003 DISCONNECT_REQ REASON 16",
        "ended by station",
        "session closed: leave 200, disconnect 200",
    ]
    assert session["timeline"][0].endswith("udp prflx ipv4 private, no track")
    dumped = str(media.journal)
    assert "EXAMPLE" not in dumped and "example/topic" not in dumped
    failures = [r for r in caplog.records if "Camera session failed" in r.getMessage()]
    assert len(failures) == 1
    assert "'result': 'no_video'" in failures[0].getMessage()

    # The next session tells how long the cameras were idle, and how long
    # ago the cloud last sent a message.
    go2rtc.video = True
    await _image(hass)
    assert media.journal[1]["idle_s"] >= 0
    assert media.journal[1]["cloud_rx_age_s"] >= 0


async def test_journal_survives_restart(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Sessions, image requests and warnings are kept across a restart."""
    await _image(hass)
    logging.getLogger("homeassistant.components.go2rtc.server").warning(
        "15:11:30 WRN [webrtc] ICE failed for 192.0.2.7:5000 user@example.invalid"
    )
    logging.getLogger("homeassistant.components.go2rtc.server").info("ignored")
    assert await hass.config_entries.async_unload(camera_entry.entry_id)
    await hass.async_block_till_done()
    stored = hass_storage[f"{DOMAIN}.{camera_entry.entry_id}.camera_journal"]["data"]
    assert [session["result"] for session in stored["sessions"]] == ["video"]
    assert stored["image_requests"][0]["answer"] == "fresh"
    (line,) = [line for line in stored["log"] if "ICE" in line["message"]]
    assert line["message"] == ("15:11:30 WRN [webrtc] ICE failed for [address] [email]")
    assert line["level"] == "WARNING"

    # Captured no more once unloaded.
    logging.getLogger("homeassistant.components.go2rtc.server").warning("after")
    assert await hass.config_entries.async_setup(camera_entry.entry_id)
    await hass.async_block_till_done()
    diagnostics = await camera_entry.runtime_data.media.async_diagnostics()
    (session,) = camera_entry.runtime_data.media.journal
    assert session["before_restart"] is True
    assert diagnostics["image_requests"][0]["before_restart"] is True
    assert not [line for line in diagnostics["log"] if line["message"] == "after"]
    assert any("ICE failed" in line["message"] for line in diagnostics["log"])


async def test_image_request_given_up(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """An image Home Assistant stopped waiting for is counted apart."""
    client = _client(client_holder)
    runtime = camera_entry.runtime_data
    media = runtime.media
    station = next(station for station in runtime.stations if station.id == 101)
    client.gate = asyncio.Event()
    request = asyncio.ensure_future(media.async_image(station))
    await until(lambda: len(client.lives) == 1)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    client.gate.set()
    await _settle(hass)
    diagnostics = await media.async_diagnostics()
    images = diagnostics["images"]["101"]
    assert (images["requests"], images["gave_up"], images["fresh"]) == (1, 1, 0)
    (request,) = diagnostics["image_requests"]
    assert request["answer"] == "gave_up"
    assert request["station_id"] == 101
    assert request["took_s"] >= 0
    # The image is still taken, for the next request.
    assert "last_image_at" in images
    assert await _image(hass) == JPEG


async def test_viewer_journal(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """Live views, renewals and the end of their session are kept."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    ws = await hass_ws_client(hass)
    subscription = await _offer(ws)
    await _events(ws, 3)
    await until(lambda: media._journal.viewers()[0]["result"] == "watching")

    # The station renews the session: video is back in the new one.
    await client.lives[0].renewed()
    await until(lambda: len(media.journal[0].get("events", [])) == 3)

    state = (await media.async_diagnostics())["state"]
    assert state["activity"] == "live_view"
    assert (state["station"], state["users"], state["viewers"]) == (101, 1, 1)
    assert state["relay"] is True

    await ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": subscription}
    )
    await ws.receive_json()
    await until(lambda: client.lives[0].exited.is_set())

    (session,) = media.journal
    assert session["purpose"] == "live_view"
    assert session["result"] == "video"
    assert session["negotiations"] == 2
    assert session["end"] == "unused"
    events = [event.split(" s ", 1)[1] for event in session["events"]]
    assert events[0] == "viewer started (1 watching)"
    assert events[1] == "renewal 2 negotiated"
    assert re.fullmatch(r"video back \d+\.\d s after renewal 2", events[2])
    assert events[3] == "viewer left (0 watching)"

    diagnostics = await media.async_diagnostics()
    (viewer,) = diagnostics["viewers"]
    assert list(viewer) == [key for key in VIEWER_KEYS if key in viewer]
    assert viewer["station_id"] == 101
    assert viewer["result"] == "left"
    assert viewer["session"] == "started"
    assert viewer["sent"] == "1 viewer(s): video 25 packets"
    assert 0 <= viewer["ready_s"] <= viewer["closed_s"]
    assert "answered_s" in viewer
    assert diagnostics["state"]["activity"] == "idle"
    assert diagnostics["go2rtc"]["version"] == "1.9.15"
    assert diagnostics["go2rtc"]["managed_by_home_assistant"] is True
    assert set(diagnostics["go2rtc"]["streams"]) == {"session", "relay", "call", "ring"}

    # A live view the station refuses is kept with what the browser was told.
    client.live_errors[101] = StationBusyError("busy", mid="24021", rslt=486)
    await _offer(ws)
    await _events(ws, 2)
    refused = media._journal.viewers()[1]
    assert refused["result"] == "error: station_busy"
    assert "ready_s" not in refused


async def test_busy_station_keeps_its_camera(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """A busy station (486) never shows another station's image."""
    client = _client(client_holder)
    await _image(hass)
    _age_cache(camera_entry, 31)
    client.live_errors[101] = StationBusyError("busy", mid="24021", rslt=486)
    assert await _image(hass) == JPEG
    await _settle(hass)
    assert [live.terminal for live in client.lives] == [101, 101]


async def test_session_lock_shared_with_buttons(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """An output command waits while a session is being opened."""
    client = _client(client_holder)
    client.gate = asyncio.Event()
    image = hass.async_create_task(_image(hass))
    await until(lambda: bool(client.lives))
    press = hass.async_create_task(
        hass.services.async_call(
            BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: ACTION_1}, blocking=True
        )
    )
    await asyncio.sleep(0.05)
    client.open_door.assert_not_awaited()
    client.gate.set()
    await image
    await press
    client.open_door.assert_awaited_once_with(Output.UNLOCK, 101, 5)


async def _press(hass: HomeAssistant, entity_id: str = ACTION_1) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


async def test_gate_presses_share_one_session(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """Open, stop, close: one monitoring session, the next presses are immediate."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    for _ in range(3):
        await _press(hass)
    assert [live.terminal for live in client.lives] == [101]
    assert client.open_door.await_count == 3
    # Kept for the next presses, without viewers.
    assert media.live_on(101)
    assert not client.lives[0].exited.is_set()


async def test_command_session_ends_after_the_hold(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command session closes once nobody pressed for a while."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.COMMAND_HOLD", 0.1)
    client = _client(client_holder)
    await _press(hass)
    await until(lambda: client.lives[0].exited.is_set())
    assert not camera_entry.runtime_data.media.live
    await _press(hass, ACTION_2)
    assert len(client.lives) == 2


async def test_presses_do_not_pile_up(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """One press sent and one waiting at most: more are refused, not queued."""
    client = _client(client_holder)
    client.gate = asyncio.Event()
    first = hass.async_create_task(_press(hass))
    second = hass.async_create_task(_press(hass))
    await until(lambda: bool(client.lives))
    with pytest.raises(HomeAssistantError) as err:
        await _press(hass)
    assert err.value.translation_key == "command_pending"
    activity = "sensor.aiphone_jo_1mdw_camera_activity"
    await until(lambda: hass.states.get(activity).state == "command")
    client.gate.set()
    await first
    await second
    assert len(client.lives) == 1
    assert client.open_door.await_count == 2
    await until(lambda: hass.states.get(activity).state != "command")


async def test_command_session_keeps_other_cameras_waiting(
    hass: HomeAssistant, camera_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """During the hold, another station's image keeps its last one."""
    client = _client(client_holder)
    assert await _image(hass, BACK_CAMERA) == JPEG
    _age_cache(camera_entry, 31, 102)
    await _press(hass)
    assert [live.terminal for live in client.lives] == [102, 101]
    assert await _image(hass, BACK_CAMERA) == JPEG
    await asyncio.sleep(0.1)  # Its refresh, in the background, opens nothing.
    assert [live.terminal for live in client.lives] == [102, 101]
    # Its own station's camera, which has no image yet, takes none from the
    # kept session: nobody reads the relay, which go2rtc then does not feed.
    with pytest.raises(HomeAssistantError):
        await _image(hass)
    assert len(client.lives) == 2


async def test_press_goes_through_a_live_view(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    hass_ws_client: Any,
) -> None:
    """A live view of any station carries the command, without a new session."""
    client = _client(client_holder)
    ws = await hass_ws_client(hass)
    await _offer(ws, BACK_CAMERA)
    await _events(ws, 3)
    await _press(hass)
    assert [live.terminal for live in client.lives] == [102]
    client.open_door.assert_awaited_once()


async def test_go2rtc_unavailable(
    hass: HomeAssistant, config_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """Without go2rtc, the camera is unavailable with an explanation."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get(CAMERA).state == STATE_UNAVAILABLE
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "go2rtc_unavailable")
    assert not issues.async_get_issue(DOMAIN, "video_unsupported")
    assert hass.states.get(ACTION_1) is not None


async def test_video_unsupported(
    hass: HomeAssistant,
    go2rtc: FakeGo2Rtc,
    config_entry: MockConfigEntry,
    client_holder: ClientHolder,
) -> None:
    """A library without live sessions keeps the camera unavailable."""

    def without_live(client: FakeClient) -> None:
        del client.live_monitor

    client_holder.setup = without_live
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(CAMERA).state == STATE_UNAVAILABLE
    assert ir.async_get(hass).async_get_issue(DOMAIN, "video_unsupported")


async def _offer(ws: Any, entity_id: str = CAMERA) -> int:
    await ws.send_json_auto_id(
        {"type": "camera/webrtc/offer", "entity_id": entity_id, "offer": "v=0 offer"}
    )
    result = await ws.receive_json()
    assert result["success"], result
    return result["id"]


async def _events(ws: Any, count: int) -> list[dict[str, Any]]:
    return [(await ws.receive_json())["event"] for _ in range(count)]


async def test_webrtc_live_view(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """Viewers share one live session, stopped when the last one leaves."""
    client = _client(client_holder)
    first_ws = await hass_ws_client(hass)
    first = await _offer(first_ws)
    session, answer, candidate = await _events(first_ws, 3)
    assert session["type"] == "session"
    assert answer == {"type": "answer", "answer": VIEWER_ANSWER}
    assert candidate["type"] == "candidate"
    assert candidate["candidate"]["candidate"] == VIEWER_CANDIDATE
    assert go2rtc.viewer_messages[0] == {"type": "webrtc/offer", "value": "v=0 offer"}
    assert client.lives[0].renew is True
    relay = f"aiphone_jo_{camera_entry.entry_id}_live"
    assert go2rtc.viewer_streams == [relay]
    assert camera_entry.runtime_data.media.live

    await first_ws.send_json_auto_id(
        {
            "type": "camera/webrtc/candidate",
            "entity_id": CAMERA,
            "session_id": session["session_id"],
            "candidate": {"candidate": "candidate:browser", "sdpMLineIndex": 0},
        }
    )
    assert (await first_ws.receive_json())["success"]
    await until(
        lambda: (
            {"type": "webrtc/candidate", "value": "candidate:browser"}
            in go2rtc.viewer_messages
        )
    )

    # Images come from the running live view, without a new session.
    assert await _image(hass) == JPEG
    assert go2rtc.frames == [relay]

    second_ws = await hass_ws_client(hass)
    second = await _offer(second_ws)
    await _events(second_ws, 3)
    assert len(client.lives) == 1
    assert go2rtc.viewers_total == 2

    await first_ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": first}
    )
    await first_ws.receive_json()
    await until(lambda: go2rtc.viewers_open == 1)
    assert not client.lives[0].exited.is_set()

    await second_ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": second}
    )
    await second_ws.receive_json()
    await until(lambda: client.lives[0].exited.is_set())
    await until(lambda: go2rtc.viewers_open == 0)
    assert not camera_entry.runtime_data.media.live


async def test_live_image_waits_for_video(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """While the live view restarts (session renewed), images wait for video."""
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await _events(ws, 3)
    relay = f"aiphone_jo_{camera_entry.entry_id}_live"
    go2rtc.video = False
    image = hass.async_create_task(_image(hass))
    await asyncio.sleep(0.3)
    assert not image.done()
    assert go2rtc.frames == []
    go2rtc.video = True
    assert await image == JPEG
    assert go2rtc.frames == [relay]


async def test_webrtc_continuous(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """Renewed sessions are pushed into the stream; viewers stay connected."""
    client = _client(client_holder)
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await _events(ws, 3)
    live = client.lives[0]
    stream = f"aiphone_jo_{camera_entry.entry_id}"
    for _ in range(2):
        live.end()
        await asyncio.sleep(0.1)
        await live.renewed()
    assert [name for name, _ in go2rtc.ingests] == [stream] * 3
    assert len(live.answers) == 3
    assert len(client.lives) == 1
    assert go2rtc.viewers_open == 1
    assert not live.exited.is_set()
    assert camera_entry.runtime_data.media.live

    # Renewal gave up: viewers are told and disconnected.
    live.give_up(AiphoneJoError("unreachable"))
    (error,) = await _events(ws, 1)
    assert error == {"type": "error", "code": "live_ended", "message": LIVE_STOPPED}
    await until(lambda: live.exited.is_set())
    await until(lambda: go2rtc.viewers_open == 0)
    assert not camera_entry.runtime_data.media.live


async def test_webrtc_viewer_grace(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session outlives the last viewer briefly, for a viewer coming back."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIEWER_GRACE", 0.5)
    client = _client(client_holder)
    ws = await hass_ws_client(hass)
    first = await _offer(ws)
    await _events(ws, 3)
    await ws.send_json_auto_id({"type": "unsubscribe_events", "subscription": first})
    await ws.receive_json()
    await until(lambda: go2rtc.viewers_open == 0)
    assert camera_entry.runtime_data.media.live

    await _offer(ws)
    await _events(ws, 3)
    assert len(client.lives) == 1
    await asyncio.sleep(0.6)
    assert not client.lives[0].exited.is_set()


async def test_returning_viewer_is_not_delayed_by_an_image(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A camera opened again joins the kept session at once, image or not.

    Opening a camera asks for its image, then for its live view. While the
    session is kept after its last viewer left, nothing reads the relay and
    go2rtc lists no video in it: the image waited for that video in vain,
    the session ended meanwhile as unused, and the live view only started
    once the wait was over, on a new session (report of #60).
    """
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIEWER_GRACE", 1.0)
    monkeypatch.setattr("custom_components.aiphone_jo.media.LIVE_IMAGE_WAIT", 2.0)
    monkeypatch.setattr("custom_components.aiphone_jo.media.CACHED_IMAGE_WAIT", 2.0)
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    assert await _image(hass) == JPEG
    ws = await hass_ws_client(hass)
    first = await _offer(ws)
    await _events(ws, 3)
    await ws.send_json_auto_id({"type": "unsubscribe_events", "subscription": first})
    await ws.receive_json()
    await until(lambda: go2rtc.viewers_open == 0)
    assert media.live_on(101)
    frames = list(go2rtc.frames)

    image = hass.async_create_task(_image(hass))
    await asyncio.sleep(0.05)
    await _offer(ws)
    await _events(ws, 3)
    # The session kept for a returning viewer is the one it watches.
    assert [live.terminal for live in client.lives] == [101, 101]
    assert not client.lives[1].exited.is_set()
    viewer = media._journal.viewers()[-1]
    assert (viewer["session"], viewer["result"]) == ("joined", "watching")
    assert viewer["ready_s"] < 1.0
    # The image is the last one, answered at once: none is read from a relay
    # that no viewer feeds.
    assert await image == JPEG
    request = media._journal.image_requests()[-1]
    assert request["answer"] == "cached"
    assert request["took_s"] < 1.0
    assert go2rtc.frames == frames
    assert "last_error" not in media._journal.images()["101"]


async def test_webrtc_viewer_leaves_while_starting(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A browser that leaves before the live view starts does not keep it on."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIEWER_GRACE", 0.1)
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    go2rtc.video = False
    ws = await hass_ws_client(hass)
    subscription = await _offer(ws)
    (session,) = await _events(ws, 1)
    assert session["type"] == "session"
    # The session runs, waiting for video, when the browser leaves.
    await until(lambda: media.live)
    await ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": subscription}
    )
    await ws.receive_json()
    go2rtc.video = True
    await until(lambda: client.lives[0].exited.is_set())
    assert not media.live
    assert go2rtc.viewers_open == 0


async def test_webrtc_without_relay(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """Without go2rtc's RTSP server, the live view stops with the session."""
    go2rtc.rtsp = False
    client = _client(client_holder)
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await _events(ws, 3)
    stream = f"aiphone_jo_{camera_entry.entry_id}"
    assert client.lives[0].renew is False
    assert go2rtc.viewer_streams == [stream]
    assert [name for name, _ in go2rtc.puts] == [stream]
    client.lives[0].end()
    (error,) = await _events(ws, 1)
    assert error == {"type": "error", "code": "live_ended", "message": LIVE_ENDED}
    await until(lambda: client.lives[0].exited.is_set())
    await until(lambda: go2rtc.viewers_open == 0)

    ws2 = await hass_ws_client(hass)
    await _offer(ws2)
    await _events(ws2, 3)
    assert len(client.lives) == 2


async def test_webrtc_start_failure(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    hass_ws_client: Any,
) -> None:
    """A station still busy after the retries gives a clear error."""
    client = _client(client_holder)
    client.live_errors[101] = StationBusyError("busy", mid="24021", rslt=486)
    ws = await hass_ws_client(hass)
    await _offer(ws)
    session, error = await _events(ws, 2)
    assert session["type"] == "session"
    assert error == {"type": "error", "code": "station_busy", "message": STATION_BUSY}
    assert len(client.lives) == 4  # First attempt and three retries.
    media = camera_entry.runtime_data.media
    assert not media.live
    assert media.activity == (CameraActivity.BUSY, 101)


async def test_live_view_waits_for_a_busy_station(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    hass_ws_client: Any,
) -> None:
    """A station busy for a moment (a session closing) is asked again."""
    client = _client(client_holder)
    client.live_errors[101] = StationBusyError("busy", mid="24021", rslt=486)
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await until(lambda: len(client.lives) >= 1)
    del client.live_errors[101]
    _session, answer, _candidate = await _events(ws, 3)
    assert answer["type"] == "answer"
    media = camera_entry.runtime_data.media
    assert media.live_on(101)
    assert media.activity == (CameraActivity.LIVE_VIEW, 101)


async def test_live_view_of_another_station(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One station at a time: a live view keeps the other cameras on hold."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIEWER_GRACE", 5)
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    assert await _image(hass, BACK_CAMERA) == JPEG
    _age_cache(camera_entry, 31, 102)

    front_ws = await hass_ws_client(hass)
    front = await _offer(front_ws)
    await _events(front_ws, 3)
    assert [live.terminal for live in client.lives] == [102, 101]
    assert hass.states.get(CAMERA).state == "streaming"
    assert hass.states.get(BACK_CAMERA).state != "streaming"

    # The other camera keeps its last image and cannot start a live view.
    assert await _image(hass, BACK_CAMERA) == JPEG
    back_ws = await hass_ws_client(hass)
    await _offer(back_ws, BACK_CAMERA)
    session, error = await _events(back_ws, 2)
    assert session["type"] == "session"
    assert error == {"type": "error", "code": "camera_busy", "message": CAMERA_BUSY}
    assert len(client.lives) == 2
    assert media.live_on(101)

    # Once the live view is closed, the other station takes the session over
    # without waiting for the grace period.
    await front_ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": front}
    )
    await front_ws.receive_json()
    await until(lambda: go2rtc.viewers_open == 0)
    assert media.live_on(101)
    await _offer(back_ws, BACK_CAMERA)
    await _events(back_ws, 3)
    assert client.lives[1].exited.is_set()
    assert client.lives[2].terminal == 102
    assert media.live_on(102)
    assert hass.states.get(BACK_CAMERA).state == "streaming"


async def test_live_view_goes_before_queued_images(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """A live view interrupts the image of another station and skips the queue."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    assert await _image(hass) == JPEG
    assert await _image(hass, BACK_CAMERA) == JPEG
    _age_cache(camera_entry, 31, 101)
    _age_cache(camera_entry, 31, 102)
    client.gate = asyncio.Event()
    # Both cameras return their last image at once and refresh it meanwhile:
    # the front image starts a session, the back one waits for it.
    assert await _image(hass) == JPEG
    assert await _image(hass, BACK_CAMERA) == JPEG
    await asyncio.sleep(0.05)
    ws = await hass_ws_client(hass)
    await _offer(ws, BACK_CAMERA)
    # The front session waits for the station's answer: never interrupted
    # then, since a session the station starts anyway would keep it busy.
    await asyncio.sleep(0.05)
    assert not client.lives[2].cancelled
    frames = len(go2rtc.frames)
    client.gate.set()
    session, answer, _candidate = await _events(ws, 3)
    assert session["type"] == "session"
    assert answer["type"] == "answer"
    # It then left at once, without its image, and the queued back image
    # opened no session of its own.
    assert client.lives[2].exited.is_set()
    assert [live.terminal for live in client.lives] == [101, 102, 101, 102]
    assert len(go2rtc.frames) == frames
    assert media.live_on(102)
    # The front camera keeps its last image.
    assert media.cached_image(101) == JPEG


async def test_waiting_image_left_for_a_live_view(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """A first image left for a live view returns no image, cleanly."""
    client = _client(client_holder)
    client.gate = asyncio.Event()
    image = hass.async_create_task(_image(hass))
    await until(lambda: len(client.lives) == 1)
    ws = await hass_ws_client(hass)
    await _offer(ws, BACK_CAMERA)
    await asyncio.sleep(0.05)
    client.gate.set()
    with pytest.raises(HomeAssistantError):
        await image
    assert not client.lives[0].cancelled
    assert client.lives[0].exited.is_set()
    await _events(ws, 3)
    assert camera_entry.runtime_data.media.live_on(102)


async def test_camera_activity_sensor(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    hass_ws_client: Any,
) -> None:
    """The activity sensor tells what the shared session is doing, and where."""
    activity = "sensor.aiphone_jo_1mdw_camera_activity"
    client = _client(client_holder)
    assert hass.states.get(activity).state == "idle"
    assert hass.states.get(activity).attributes["station"] is None
    client.gate = asyncio.Event()
    image = hass.async_create_task(_image(hass, BACK_CAMERA))
    await until(lambda: hass.states.get(activity).state == "image")
    assert hass.states.get(activity).attributes["station"] == "Back"
    client.gate.set()
    await image
    await until(lambda: hass.states.get(activity).state == "idle")
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await _events(ws, 3)
    await until(lambda: hass.states.get(activity).state == "live_view")
    assert hass.states.get(activity).attributes["station"] == "Front"


async def test_refused_station_rests(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
) -> None:
    """After a refusal, a camera does not ask its station again at once."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    assert await _image(hass) == JPEG
    _age_cache(camera_entry, 31)
    client.live_errors[101] = StationBusyError("busy", mid="24021", rslt=486)
    assert await _image(hass) == JPEG
    await _settle(hass)
    assert len(client.lives) == 2
    assert media.activity == (CameraActivity.BUSY, 101)
    # Every image during the delay keeps the last one, without a session.
    for _ in range(3):
        assert await _image(hass) == JPEG
        await _settle(hass)
    assert len(client.lives) == 2
    # After the delay, the station is asked again.
    del client.live_errors[101]
    media._refused[101] -= 31
    assert await _image(hass) == JPEG
    await _settle(hass)
    assert len(client.lives) == 3
    assert media.activity == (CameraActivity.IDLE, None)
    assert hass.states.get("sensor.aiphone_jo_1mdw_camera_activity").state == "idle"


async def test_live_view_joins_the_image_session(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """A viewer waiting for an image of the same station keeps its session."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    assert await _image(hass, BACK_CAMERA) == JPEG
    _age_cache(camera_entry, 31, 102)
    client.gate = asyncio.Event()
    assert await _image(hass, BACK_CAMERA) == JPEG
    await asyncio.sleep(0.05)
    ws = await hass_ws_client(hass)
    await _offer(ws, BACK_CAMERA)
    await asyncio.sleep(0.05)
    client.gate.set()
    await _events(ws, 3)
    await asyncio.sleep(0.1)  # Longer than the grace period.
    assert [live.terminal for live in client.lives] == [102, 102]
    assert not client.lives[1].exited.is_set()
    assert media.live_on(102)


async def test_first_image_waits_for_the_session(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A camera without any image waits for another station's live view."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.FIRST_IMAGE_POLL", 0.05)
    client = _client(client_holder)
    front_ws = await hass_ws_client(hass)
    front = await _offer(front_ws)
    await _events(front_ws, 3)
    assert [live.terminal for live in client.lives] == [101]

    image = hass.async_create_task(_image(hass, BACK_CAMERA))
    await asyncio.sleep(0.3)
    assert not image.done()
    await front_ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": front}
    )
    await front_ws.receive_json()
    assert await image == JPEG
    assert [live.terminal for live in client.lives] == [101, 102]


async def test_first_image_gives_up(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without any image, a camera still busy after the wait has no image."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.FIRST_IMAGE_WAIT", 0.3)
    monkeypatch.setattr("custom_components.aiphone_jo.media.FIRST_IMAGE_POLL", 0.05)
    client = _client(client_holder)
    front_ws = await hass_ws_client(hass)
    await _offer(front_ws)
    await _events(front_ws, 3)
    with pytest.raises(HomeAssistantError):
        await _image(hass, BACK_CAMERA)
    assert [live.terminal for live in client.lives] == [101]


async def test_image_survives_home_assistant_timeout(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """When Home Assistant gives up (10 s), the image is still taken and kept."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    [front, _back] = camera_entry.runtime_data.camera_stations
    go2rtc.video = False
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await media.async_image(front)
    # The video arrives after Home Assistant gave up, within VIDEO_TIMEOUT.
    go2rtc.video = True
    await _settle(hass)
    assert media.cached_image(101) == JPEG
    assert await _image(hass) == JPEG
    assert len(client.lives) == 1


async def test_unload_stops_live_view(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
) -> None:
    """Unloading the entry ends the live session."""
    client = _client(client_holder)
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await _events(ws, 3)
    assert await hass.config_entries.async_unload(camera_entry.entry_id)
    assert client.lives[0].exited.is_set()
    await until(lambda: go2rtc.viewers_open == 0)


async def test_remove_entry_clears_notices(
    hass: HomeAssistant, config_entry: MockConfigEntry, client_holder: ClientHolder
) -> None:
    """Repair notices disappear with the integration."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "go2rtc_unavailable")
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "go2rtc_unavailable")


@pytest.fixture
def media_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give up early on a session that received nothing."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.MEDIA_WAIT", 0.1)


@pytest.mark.usefixtures("media_wait")
async def test_session_without_media_is_started_again(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A session through which nothing arrives is replaced by a new one, once."""
    client = _client(client_holder)
    media = camera_entry.runtime_data.media
    go2rtc.silent_sessions = 1
    caplog.set_level(logging.WARNING)
    assert await _image(hass) == JPEG
    assert len(client.lives) == 2
    assert all(live.exited.is_set() for live in client.lives)
    first, second = media.journal
    assert list(first) == [key for key in SESSION_KEYS if key in first]
    assert (first["result"], first["end"]) == ("no_media", "no_media")
    assert first["detail"].startswith("No video received (")
    assert "media_s" not in first
    assert "attempt" not in first
    assert (second["result"], second["attempt"]) == ("video", 2)
    assert second["media_s"] >= 0
    (warning,) = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "Camera session" in record.getMessage()
    ]
    assert warning.startswith("Camera session received nothing, starting another one")
    # A retried session is not a failure: no problem reported.
    assert media._logged_error is None


@pytest.mark.usefixtures("media_wait")
async def test_second_session_without_media_fails(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """Only one new session: when it gets nothing either, the image fails."""
    go2rtc.video = False
    with pytest.raises(HomeAssistantError):
        await _image(hass)
    assert len(_client(client_holder).lives) == 2
    results = [session["result"] for session in camera_entry.runtime_data.media.journal]
    assert results == ["no_media", "no_video"]


@pytest.mark.usefixtures("media_wait")
async def test_second_session_waits_for_late_media(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last session gets the whole wait: media that comes late is served."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIDEO_TIMEOUT", 2.0)
    # Later than MEDIA_WAIT (0.1 s here), long before VIDEO_TIMEOUT.
    go2rtc.media_delay = 0.3
    assert await _image(hass) == JPEG
    assert len(_client(client_holder).lives) == 2
    first, second = camera_entry.runtime_data.media.journal
    assert first["result"] == "no_media"
    assert (second["result"], second["attempt"]) == ("video", 2)


@pytest.mark.usefixtures("media_wait")
async def test_sessions_are_negotiated_as_offered(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """Every session, the new one too: the offer and the answer go as they are."""
    client = _client(client_holder)
    go2rtc.silent_sessions = 1
    assert await _image(hass) == JPEG
    assert len(client.lives) == 2
    # go2rtc gets the relay's offer, where either side may open the
    # encryption, and the relay the answer of go2rtc, which waits for it.
    offers = [body for _, body in go2rtc.ingests]
    assert all("a=setup:actpass" in offer for offer in offers)
    answers = [live.answer or "" for live in client.lives]
    assert all("a=setup:passive" in answer for answer in answers)
    assert not any("a=setup:active" in answer for answer in answers)
    journal = camera_entry.runtime_data.media.journal
    assert not any("encryption" in session for session in journal)


@pytest.mark.usefixtures("media_wait")
async def test_session_with_media_is_given_its_time(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """A session that receives audio works: its video is awaited, not replaced."""
    go2rtc.video = False
    go2rtc.audio_without_video = True
    with pytest.raises(HomeAssistantError):
        await _image(hass)
    assert len(_client(client_holder).lives) == 1
    (session,) = camera_entry.runtime_data.media.journal
    assert session["result"] == "no_video"
    assert session["media_s"] >= 0


async def test_images_survive_restart(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
    hass_storage: dict[str, Any],
) -> None:
    """After a restart, the camera shows its last image while taking a new one."""
    assert await _image(hass) == JPEG
    assert await hass.config_entries.async_unload(camera_entry.entry_id)
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{camera_entry.entry_id}.camera_images"
    stored = hass_storage[key]["data"]["images"]["101"]
    assert base64.b64decode(stored["jpeg"]) == JPEG
    assert stored["taken"] <= datetime.now(UTC).timestamp()

    client = _client(client_holder)
    client.gate = asyncio.Event()
    go2rtc.frame = b"\xff\xd8new\xff\xd9"
    assert await hass.config_entries.async_setup(camera_entry.entry_id)
    await hass.async_block_till_done()
    media = camera_entry.runtime_data.media
    images = (await media.async_diagnostics())["images"]["101"]
    assert images["cached_before_restart"] is True
    # Kept with its age: older than the refresh interval, it is refreshed.
    _age_cache(camera_entry, 31)
    # Answered at once, though the new session waits for the station.
    async with asyncio.timeout(1):
        assert await _image(hass) == JPEG
    client.gate.set()
    await _settle(hass)
    assert await _image(hass) == b"\xff\xd8new\xff\xd9"
    images = (await media.async_diagnostics())["images"]["101"]
    assert images["cached_before_restart"] is False

    assert await hass.config_entries.async_remove(camera_entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_live_image_answers_with_the_last_one(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """During a live view without video, the last image is returned in time."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.CACHED_IMAGE_WAIT", 0.1)
    assert await _image(hass) == JPEG
    ws = await hass_ws_client(hass)
    await _offer(ws)
    await _events(ws, 3)
    _age_cache(camera_entry, 31)
    go2rtc.video = False
    go2rtc.frame = b"\xff\xd8new\xff\xd9"
    async with asyncio.timeout(1):
        assert await _image(hass) == JPEG
    # The frame of the live view still comes, for the next request.
    go2rtc.video = True
    media = camera_entry.runtime_data.media
    await until(lambda: media.cached_image(101) == b"\xff\xd8new\xff\xd9")
    answers = [request["answer"] for request in media._journal.image_requests()]
    assert answers == ["fresh", "cached"]


async def test_viewer_sending_followed(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    go2rtc: FakeGo2Rtc,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What go2rtc sends the viewers is read while they watch, not only at the end."""
    monkeypatch.setattr("custom_components.aiphone_jo.media.VIEWER_POLL", 0.02)
    media = camera_entry.runtime_data.media
    ws = await hass_ws_client(hass)
    subscription = await _offer(ws)
    await _events(ws, 3)
    await until(lambda: "sent_s" in media._journal.viewers()[0])
    # The browser left go2rtc before Home Assistant closes the live view.
    go2rtc.stream_viewers.clear()
    await ws.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": subscription}
    )
    await ws.receive_json()
    await until(lambda: media._journal.viewers()[0]["result"] == "left")
    (viewer,) = media._journal.viewers()
    assert list(viewer) == [key for key in VIEWER_KEYS if key in viewer]
    assert viewer["sent"] == "1 viewer(s): video 25 packets"
    assert viewer["sent_at_close"] == "no viewer"
    assert 0 <= viewer["sent_s"] <= viewer["closed_s"]
    assert not media._viewer_follows


OPEN_CAPTURE = "custom_components.aiphone_jo.probe.open_capture"


@pytest.fixture
async def probed_entry(
    hass: HomeAssistant,
    go2rtc: FakeGo2Rtc,
    config_entry: MockConfigEntry,
    client_holder: ClientHolder,
) -> MockConfigEntry:
    """Loaded entry with the packet probe enabled."""
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PACKET_PROBE: True}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


def _kinds(session: dict[str, Any]) -> list[str]:
    """What the probe counted, without the times."""
    return [line.split(" s ", 1)[1] for line in session["wire"]]


async def test_packet_probe_is_off_by_default(
    hass: HomeAssistant, camera_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the option, no socket is opened and the journal says nothing."""
    opened: list[Any] = []
    monkeypatch.setattr(OPEN_CAPTURE, opened.append)
    assert await _image(hass) == JPEG
    (session,) = camera_entry.runtime_data.media.journal
    assert opened == []
    assert not {"probe", "wire"} & set(session)


async def test_packet_probe_in_the_journal(
    hass: HomeAssistant, probed_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the option, what the start exchanged with the relay is in the journal."""
    wire = Wire()

    def opener(addresses: list[bytes]) -> Any:
        opened = wire.open(addresses)
        wire.send(
            udp4(HOME4, RELAY4, stun(0x0001)),
            udp4(RELAY4, HOME4, stun(0x0101)),
            udp4(RELAY4, HOME4, record(22, 0, handshake(1))),
            udp4(HOME4, RELAY4, record(22, 0, handshake(2) + handshake(14))),
            udp4(
                RELAY4, HOME4, record(22, 0, handshake(16)) + record(22, 1, bytes(48))
            ),
            udp4(HOME4, RELAY4, record(22, 1, bytes(48))),
            udp4(RELAY4, HOME4, RTP),
            udp4(RELAY4, HOME4, RTP),
        )
        return opened

    monkeypatch.setattr(OPEN_CAPTURE, opener)
    try:
        assert await _image(hass) == JPEG
        (session,) = probed_entry.runtime_data.media.journal
        # Only the relay of the offer is listened to, and only while starting.
        assert wire.opened == [[RELAY4]]
        assert wire.reader.fileno() == -1
        assert session["result"] == "video"
        assert session["probe"] == "listened"
        assert _kinds(session) == [
            "out stun request",
            "in stun response",
            "in dtls client_hello",
            "out dtls server_hello",
            "out dtls server_hello_done",
            "in dtls client_key_exchange",
            "in dtls finished",
            "out dtls finished",
            "in media (2 until 0.0 s)",
        ]
        assert list(session) == [key for key in SESSION_KEYS if key in session]
        # Kinds, directions and times only: never an address.
        assert not re.search(r"\d+\.\d+\.\d+\.\d+", str(session["wire"]))
    finally:
        wire.close()


async def test_packet_probe_that_cannot_listen(
    hass: HomeAssistant, probed_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that cannot listen says why, and the session starts the same."""

    def refused(addresses: list[bytes]) -> Any:
        raise ProbeUnavailable("not permitted")

    monkeypatch.setattr(OPEN_CAPTURE, refused)
    assert await _image(hass) == JPEG
    (session,) = probed_entry.runtime_data.media.journal
    assert session["result"] == "video"
    assert session["probe"] == "unavailable: not permitted"
    assert "wire" not in session


async def test_packet_probe_failure_never_stops_a_session(
    hass: HomeAssistant, probed_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever breaks in the probe, the session starts and the journal goes on."""

    def broken(offer: str) -> PacketProbe:
        raise RuntimeError("example")

    monkeypatch.setattr(PacketProbe, "listen", broken)
    assert await _image(hass) == JPEG
    (session,) = probed_entry.runtime_data.media.journal
    assert session["result"] == "video"
    assert not {"probe", "wire"} & set(session)


@pytest.mark.usefixtures("media_wait")
async def test_packet_probe_follows_each_session(
    hass: HomeAssistant,
    probed_entry: MockConfigEntry,
    go2rtc: FakeGo2Rtc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session that received nothing and the one started again: one count each."""
    wires: list[Wire] = []

    def opener(addresses: list[bytes]) -> Any:
        wire = Wire()
        wires.append(wire)
        opened = wire.open(addresses)
        wire.send(udp4(HOME4, RELAY4, stun(0x0001)), udp4(RELAY4, HOME4, stun(0x0101)))
        if len(wires) == 2:
            wire.send(udp4(RELAY4, HOME4, RTP))
        return opened

    monkeypatch.setattr(OPEN_CAPTURE, opener)
    go2rtc.silent_sessions = 1
    try:
        assert await _image(hass) == JPEG
        first, second = probed_entry.runtime_data.media.journal
        assert (first["result"], second["result"]) == ("no_media", "video")
        assert _kinds(first) == ["out stun request", "in stun response"]
        assert _kinds(second) == ["out stun request", "in stun response", "in media"]
        assert [wire.reader.fileno() for wire in wires] == [-1, -1]
    finally:
        for wire in wires:
            wire.close()


async def test_packet_probe_closed_on_unload(
    hass: HomeAssistant,
    probed_entry: MockConfigEntry,
    go2rtc: FakeGo2Rtc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unloading while a session starts leaves no socket open."""
    wire = Wire()
    monkeypatch.setattr(OPEN_CAPTURE, wire.open)
    go2rtc.video = False
    try:
        image = hass.async_create_task(_image(hass))
        await until(lambda: bool(wire.opened))
        assert wire.reader.fileno() != -1
        assert await hass.config_entries.async_unload(probed_entry.entry_id)
        assert wire.reader.fileno() == -1
        with pytest.raises(HomeAssistantError):
            await image
    finally:
        wire.close()


PUBLISHER_TRACE = {
    "candidates": 2,
    "answer_setup": "active",
    "ice_s": 0.12,
    "dtls_s": 0.21,
    "ice_state": "completed",
    "state": "connected",
    "elapsed_s": 0.21,
}


async def test_sessions_open_the_app_publisher_connection(
    hass: HomeAssistant,
    camera_entry: MockConfigEntry,
    client_holder: ClientHolder,
    go2rtc: FakeGo2Rtc,
) -> None:
    """Each session opens its publisher connection first, kept in the journal."""
    client = _client(client_holder)
    factory = client.kwargs["publisher_factory"]
    assert type(factory()).__name__ == "AiortcRelayPublisher"
    media = camera_entry.runtime_data.media
    client.publisher_trace = PUBLISHER_TRACE
    assert await _image(hass) == JPEG
    (entry,) = media.journal
    assert entry["result"] == "video"
    assert entry["publisher"] == PUBLISHER_TRACE
    assert list(entry) == [key for key in SESSION_KEYS if key in entry]

    # As in the app, a publisher connection that fails ends the start.
    client.publisher_trace = {"answer_setup": "active", "state": "failed"}
    client.live_errors[101] = PublisherError("DTLS not completed within 13.0 s.")
    _age_cache(camera_entry, 31)
    assert await _image(hass) == JPEG
    await _settle(hass)
    failed = media.journal[1]
    assert failed["result"] == "failed: PublisherError"
    assert failed["publisher"]["state"] == "failed"
