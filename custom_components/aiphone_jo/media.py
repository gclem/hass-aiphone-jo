"""Live view and still images of the entrance stations through go2rtc.

Each live view or image opens a monitoring session on an entrance station and
pushes it into a go2rtc stream. The intercom runs one session at a time, so
the cameras of the entrance stations share it: while it serves the live view
of one station (or an answered call), the other cameras keep their last
image.

The station ends each session after about a minute; while viewers are
connected, a new session is opened each time and viewers keep watching
through the relay stream (see :mod:`.go2rtc`), with a gap of a few seconds.
Without the relay (go2rtc's RTSP server disabled), viewers read the session
stream and the live view stops with the session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from homeassistant.components.camera import (
    WebRTCAnswer,
    WebRTCCandidate,
    WebRTCError,
    WebRTCSendMessage,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from webrtc_models import RTCIceCandidateInit

from .api import Station
from .const import (
    CONF_CALL_TALK,
    CONF_IMAGE_REFRESH,
    CONF_PACKET_PROBE,
    DEFAULT_IMAGE_REFRESH,
    DOMAIN,
)
from .go2rtc import (
    PLACEHOLDER_SOURCE,
    Go2RtcBridge,
    Go2RtcError,
    Go2RtcViewer,
    SessionWatch,
    async_get_server,
)
from .health import PROBLEM_CAMERA_FAILED
from .image_cache import ImageCache
from .journal import (
    IMAGE_CACHED,
    IMAGE_FRESH,
    IMAGE_GAVE_UP,
    IMAGE_NONE,
    CameraJournal,
    SessionEntry,
    ViewerEntry,
)
from .probe import PacketProbe
from .talk import SendOffer, TalkPath, TalkServer
from .vendor.aiphone_jo import (
    AiphoneEvent,
    AiphoneJoError,
    MessageEvent,
    ResponseTimeoutError,
    SessionEndedEvent,
    SessionRecordEvent,
    SessionStatus,
    StationBusyError,
)
from .vendor.aiphone_jo.const import Mid
from .vendor.aiphone_jo.frames import body, header

if TYPE_CHECKING:
    from .coordinator import AiphoneJoRuntime

_LOGGER = logging.getLogger(__name__)

# Names of the signalling messages, for the journal ("24021 MONITOR_REP").
MID_NAMES = {
    value: name
    for name, value in vars(Mid).items()
    if name.isupper() and isinstance(value, str)
}
# Session identifiers followed in the signalling, at most.
FOLLOWED_SESSIONS = 20

VIDEO_TIMEOUT = 20.0
# Seconds a new session gets for its first media. When the station's video
# comes, the first packets reach go2rtc 1 to 4 seconds after its answer (4.7
# seconds seen once, with a station slow to accept); in the sessions on
# record, one that had received nothing by then never did (the relay sends
# nothing through it, while the Aiphone cloud keeps it open): it is closed
# and a new one started, once. That last one gets the whole VIDEO_TIMEOUT,
# for a station slower than those seen so far.
MEDIA_WAIT = 6.0
SESSION_ATTEMPTS = 2
# Seconds an image of the live view waits for video: when the station renews
# its session, the live stream restarts and briefly carries no video.
LIVE_IMAGE_WAIT = 8.0
# Seconds a camera without any image yet (after a restart) waits for the
# session used by another station, instead of returning no image at all.
FIRST_IMAGE_WAIT = 15.0
# Seconds a camera that has an image waits for a new one (live view of its
# station) before answering with the last one: Home Assistant gives up on an
# image after 10 seconds, and then shows none at all.
CACHED_IMAGE_WAIT = 8.0
FIRST_IMAGE_POLL = 0.5
SESSION_POLL = 1.0
# Seconds the live session is kept after the last viewer left, so a viewer that
# reconnects (dashboard reload, dialog reopened) does not open a new session.
VIEWER_GRACE = 5.0
# Seconds between two reads of what go2rtc sends the viewers, for the journal:
# by the time a browser's close reaches Home Assistant, go2rtc often dropped it.
VIEWER_POLL = 5.0
ISSUE_GO2RTC_UNAVAILABLE = "go2rtc_unavailable"
ISSUE_VIDEO_UNSUPPORTED = "video_unsupported"
ISSUES = (ISSUE_GO2RTC_UNAVAILABLE, ISSUE_VIDEO_UNSUPPORTED)
LIVE_ENDED = (
    "The live view ended: the entrance station closes each session after "
    "about one minute. Open the camera again to continue."
)
LIVE_STOPPED = (
    "The live view stopped: no new session could be opened on the entrance "
    "station. Open the camera again to retry."
)
CALL_STARTED = (
    "A call was answered: open the camera of the entrance station that rang "
    "to see the visitor."
)
CALL_ENDED = "The call ended."
STOP_MESSAGES = {
    "live_ended": LIVE_ENDED,
    "call_started": CALL_STARTED,
    "call_ended": CALL_ENDED,
}


class MediaBusyError(AiphoneJoError):
    """A live view or a call uses the monitoring session."""


def _timeout(limit: float, step: str) -> TimeoutError:
    return TimeoutError(f"Timed out after {limit:g} s {step}")


class StationRingingError(AiphoneJoError):
    """The station is calling: monitoring it may end the call."""


STATION_RINGING = (
    "This entrance station is ringing: opening the live view now could end the "
    "call. Answer the call to see the visitor, or open the camera again when "
    "the ringing stops."
)
CAMERA_BUSY = (
    "The intercom shows one entrance station at a time, and another one is "
    "being viewed or is in a call. Close it, or open this camera again when "
    "it ends."
)
STATION_BUSY = (
    "The entrance station is busy: the Aiphone app, the indoor monitor or a "
    "session that is still closing is using it. Try again in a minute."
)
STATION_NO_ANSWER = (
    "The entrance station did not answer in time (Aiphone cloud). Try again "
    "in a moment."
)
# After a station refused a session or did not answer, its camera waits this
# long before asking again: retrying at every image would keep it busy.
RETRY_DELAY = 30.0
# A live view retries a busy station a few times: a session that is closing
# frees it within seconds.
LIVE_BUSY_RETRIES = 3
LIVE_BUSY_DELAY = 3.0
# After an output command, its session is kept this long: the next presses
# (stop, close a gate...) go through it at once, without a new monitoring
# request. Camera images of other stations wait meanwhile.
COMMAND_HOLD = 40.0


class NoMediaError(Go2RtcError):
    """Nothing at all reached go2rtc from the session: worth another one."""


class CameraActivity(StrEnum):
    """What the shared monitoring session is doing, for the users."""

    IDLE = "idle"
    COMMAND = "command"
    IMAGE = "image"
    LIVE_VIEW = "live_view"
    CALL = "call"
    BUSY = "busy"


class CameraMedia:
    """Live session shared by the cameras, viewers and cached still images."""

    def __init__(self, hass: HomeAssistant, runtime: AiphoneJoRuntime) -> None:
        """Initialize."""
        self._hass = hass
        self._runtime = runtime
        entry = runtime.entry
        # Last image of each station, and when it was taken (monotonic), kept
        # across restarts.
        self._images = ImageCache(hass, entry.entry_id)
        self._logged_error: str | None = None
        server = async_get_server(hass, dict(entry.options))
        self._bridge = (
            Go2RtcBridge(server, f"aiphone_jo_{entry.entry_id}") if server else None
        )
        self.unavailable_reason: str | None = None
        if not hasattr(runtime.client, "live_monitor"):
            self.unavailable_reason = ISSUE_VIDEO_UNSUPPORTED
        elif self._bridge is None:
            self.unavailable_reason = ISSUE_GO2RTC_UNAVAILABLE
        self._live: Any = None
        self._live_station: int | None = None
        self._call_session: Any = None
        self._call_station: int | None = None
        self._call_stream: str | None = None
        self._talk_server: TalkServer | None = None
        self._talk: TalkPath | None = None
        self._watch: asyncio.Task[None] | None = None
        self._stopper: asyncio.Task[None] | None = None
        self._continuous: bool | None = None
        self._users = 0
        # One image or session start at a time: an image of one station never
        # makes a viewer of another station fail, it only delays it.
        self._lock = asyncio.Lock()
        # Viewers waiting for the lock: image refreshes give way to them.
        self._waiting_viewers = 0
        self._waiting_stations: list[int] = []
        # Station whose session is being started, and whether for a viewer.
        self._starting: tuple[int, bool] | None = None
        # When each station last refused a session or did not answer.
        self._refused: dict[int, float] = {}
        self._refused_timer: Callable[[], None] | None = None
        # Output commands being sent, and until when their session is kept.
        self._commands = 0
        self._command_until = 0.0
        self._refreshes: dict[int, asyncio.Task[bytes | None]] = {}
        self._viewers: dict[str, tuple[Go2RtcViewer, WebRTCSendMessage]] = {}
        # Browsers whose live view is still starting, and those of them that
        # already left: their viewer is dropped as soon as the start returns.
        self._opening: set[str] = set()
        self._left_early: set[str] = set()
        # What the cameras did, for the diagnostics (see the journal module).
        self._journal = CameraJournal(hass, entry.entry_id)
        # Session being started, whose signalling is followed from its start;
        # signalling sessions (CID) followed, with their journal entry.
        self._starting_entry: SessionEntry | None = None
        self._followed: dict[str, SessionEntry] = {}
        # When the last message of the Aiphone cloud was received (monotonic).
        self._last_rx: float | None = None
        # Journal entries of the running session and of its viewers.
        self._entry: SessionEntry | None = None
        self._viewer_entries: dict[str, ViewerEntry] = {}
        self._viewer_follows: dict[str, asyncio.Task[None]] = {}
        # Renewal whose video is awaited: when it was negotiated, its number.
        self._renewal: tuple[float, int] | None = None
        # Packets of the session being started, counted on the wire (option).
        self._probe: PacketProbe | None = None

    # ------------------------------------------------------------ status

    @property
    def available(self) -> bool:
        """True when the live view and images can work."""
        return self.unavailable_reason is None

    @property
    def live(self) -> bool:
        """True while a live or call session feeds the stream."""
        return self._live is not None or self._call_session is not None

    @property
    def session_station(self) -> int | None:
        """Station whose session feeds the stream, if any."""
        if self._call_session is not None:
            return self._call_station
        if self._live is not None:
            return self._live_station
        return None

    def live_on(self, station_id: int) -> bool:
        """True while a live or call session of the station feeds the stream."""
        return self.live and self.session_station == station_id

    @property
    def activity(self) -> tuple[CameraActivity, int | None]:
        """What the session does now, and for which station."""
        if self._call_session is not None:
            return CameraActivity.CALL, self._call_station
        if self._commands:
            return CameraActivity.COMMAND, self.session_station
        if self._live is not None:
            kind = CameraActivity.LIVE_VIEW if self._viewers else CameraActivity.IMAGE
            return kind, self._live_station
        if self._starting is not None:
            station, viewer = self._starting
            kind = CameraActivity.LIVE_VIEW if viewer else CameraActivity.IMAGE
            return kind, station
        if (refused := self._refused_station()) is not None:
            return CameraActivity.BUSY, refused
        return CameraActivity.IDLE, None

    def _refused_station(self) -> int | None:
        now = time.monotonic()
        recent = [
            (at, station)
            for station, at in self._refused.items()
            if now - at < RETRY_DELAY
        ]
        return max(recent)[1] if recent else None

    def _note_refused(self, station_id: int) -> None:
        """The station refused a session or did not answer: wait before retrying."""
        self._refused[station_id] = time.monotonic()
        if self._refused_timer is not None:
            self._refused_timer()
        self._refused_timer = async_call_later(
            self._hass, RETRY_DELAY, self._async_refused_expired
        )
        self.async_notify()

    @callback
    def _async_refused_expired(self, _now: Any) -> None:
        self._refused_timer = None
        self.async_notify()

    @property
    def journal(self) -> list[dict[str, Any]]:
        """Last session starts, for the diagnostics (no identifier, no address)."""
        return self._journal.sessions()

    async def async_start_journal(self) -> None:
        """Restore the journal and the images kept before the restart."""
        await self._journal.async_load()
        await self._images.async_load()
        self._journal.start_capture()

    @callback
    def async_handle_event(self, event: AiphoneEvent) -> None:
        """Follow the signalling of the camera sessions, for the journal.

        Only the message ids, their result and who ended a session are kept:
        never the session identifiers nor the content of the messages.
        """
        if isinstance(event, MessageEvent):
            self._last_rx = time.monotonic()
            head = header(event.message)
            cid = head.get("CID")
            if isinstance(cid, str) and (entry := self._followed.get(cid)):
                mid = str(head.get("MID"))
                text = f"rx {mid} {MID_NAMES.get(mid, 'unknown')}"
                if (rslt := head.get("RSLT")) is not None:
                    text += f" RSLT {rslt}"
                reason = body(event.message).get("REASON")
                if isinstance(reason, int):
                    text += f" REASON {reason}"
                entry.signal(text)
        elif isinstance(event, SessionRecordEvent):
            record = event.record
            entry = self._followed.get(record.cid)
            if entry is None and record.status is SessionStatus.STARTING:
                entry = self._session_for(record.term_id)
                if entry is not None:
                    self._follow(record.cid, entry)
            if entry is not None:
                text = f"session {record.status.value}"
                if record.detail:
                    text += f": {record.detail}"
                entry.signal(text)
        elif isinstance(event, SessionEndedEvent) and (
            entry := self._followed.get(event.cid)
        ):
            entry.signal(f"ended by {event.by.value}")

    def _session_for(self, station_id: int) -> SessionEntry | None:
        """Journal entry of the session being started or renewed on the station."""
        for entry in (self._starting_entry, self._entry):
            if entry is not None and entry.data["station_id"] == station_id:
                return entry
        return None

    def _follow(self, cid: str, entry: SessionEntry) -> None:
        self._followed[cid] = entry
        while len(self._followed) > FOLLOWED_SESSIONS:
            del self._followed[next(iter(self._followed))]

    async def async_diagnostics(self) -> dict[str, Any]:
        """State of the cameras, their images, viewers and go2rtc streams."""
        now = time.monotonic()
        activity, station = self.activity
        images = self._journal.images()
        for station_id, (image, taken) in self._images.items():
            images.setdefault(str(station_id), {}).update(
                cached_age_s=round(now - taken),
                cached_bytes=len(image),
                cached_before_restart=station_id in self._images.restored,
            )
        bridge = self._bridge
        rx_age = None if self._last_rx is None else round(now - self._last_rx)
        return {
            "state": {
                "activity": activity.value,
                "station": station,
                "unavailable_reason": self.unavailable_reason,
                "users": self._users,
                "viewers": len(self._viewers),
                "viewers_starting": len(self._opening),
                "viewers_waiting": self._waiting_viewers,
                "images_refreshing": sorted(
                    station_id
                    for station_id, task in self._refreshes.items()
                    if not task.done()
                ),
                "resting_stations": sorted(
                    station_id
                    for station_id, at in self._refused.items()
                    if now - at < RETRY_DELAY
                ),
                "relay": self._continuous,
                "refresh_interval": self.refresh_interval,
                "cloud_connected": self._runtime.connected,
                "cloud_rx_age_s": rx_age,
            },
            "images": images,
            "image_requests": self._journal.image_requests(),
            "viewers": self._journal.viewers(),
            "log": self._journal.log(),
            "go2rtc": await bridge.async_describe() if bridge is not None else None,
        }

    def cached_image(self, station_id: int) -> bytes | None:
        """Last image of the station, if any."""
        cached = self._images.get(station_id)
        return cached[0] if cached is not None else None

    @property
    def _viewer_stream(self) -> str | None:
        """Stream read by viewers and live images (None: the session stream)."""
        if self._call_stream is not None:
            return self._call_stream
        bridge = self._bridge
        return bridge.relay if bridge is not None and self._continuous else None

    @property
    def refresh_interval(self) -> float:
        """Maximum age of the cached image, in seconds."""
        options = self._runtime.entry.options
        return float(options.get(CONF_IMAGE_REFRESH, DEFAULT_IMAGE_REFRESH))

    def async_update_issues(self) -> None:
        """Show why the camera is unavailable, or clear the notice."""
        for issue in ISSUES:
            if issue == self.unavailable_reason:
                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    issue,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=issue,
                )
            else:
                ir.async_delete_issue(self._hass, DOMAIN, issue)

    def _log_error(self, err: Exception) -> None:
        key = type(err).__name__
        if key != self._logged_error:
            _LOGGER.warning("Camera image or live view failed: %s (%s)", key, err)
            self._logged_error = key
            # Reported once per kind of error, like the log, not on every image.
            self._runtime.health.report(PROBLEM_CAMERA_FAILED, err)
        else:
            # Not reported again, but never lost: the debug log has each one.
            _LOGGER.debug("Camera image or live view failed: %s (%s)", key, err)

    def _keep(self, station_id: int) -> bool:
        """True when the station's last image is returned without a session."""
        if self.live_on(station_id):
            return False
        cached = self._images.get(station_id)
        if cached is not None and time.monotonic() - cached[1] < self.refresh_interval:
            return True
        if station_id == self._runtime.ringing_station_id:
            # Monitoring the station that calls may end the call.
            return True
        refused = self._refused.get(station_id)
        if refused is not None and time.monotonic() - refused < RETRY_DELAY:
            # The station refused a session or did not answer: let it rest.
            return True
        if self._command_hold():
            # Kept for the next output commands: other stations wait.
            return True
        # The session serves the live view of another station, or a call; or
        # a live view is about to start, which goes before any image.
        return (
            bool(self._viewers)
            or self._waiting_viewers > 0
            or self._call_session is not None
        )

    def _busy_elsewhere(self, station_id: int) -> bool:
        """True while the session serves another station (live view, call)."""
        if self.live_on(station_id):
            return False
        return (
            bool(self._viewers)
            or self._waiting_viewers > 0
            or self._call_session is not None
            or (self.live and self._users > 0)
            or self._command_hold()
        )

    async def _async_wait_first_image(self, station_id: int) -> None:
        """Without any image of the station yet, wait for the session a while."""
        if self.cached_image(station_id) is not None:
            return
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(FIRST_IMAGE_WAIT):
                while True:
                    if not self._busy_elsewhere(station_id):
                        return
                    await asyncio.sleep(FIRST_IMAGE_POLL)

    def _store(self, station_id: int, image: bytes) -> None:
        self._images[station_id] = (image, time.monotonic())
        if self._logged_error is not None:
            _LOGGER.info("Camera images are available again")
            self._logged_error = None

    # -------------------------------------------------------- live session

    def _check_not_ringing(self, station: Station) -> None:
        if station.id == self._runtime.ringing_station_id:
            raise StationRingingError("The entrance station is ringing")

    async def _async_start(
        self, station: Station, viewer: bool = False, wait_video: bool = True
    ) -> None:
        """Start a session of the station, recorded in the journal."""
        purpose = "command"
        if viewer:
            purpose = "live_view"
        elif wait_video:
            purpose = "image"
        for attempt in range(1, SESSION_ATTEMPTS + 1):
            try:
                await self._async_start_attempt(
                    station, viewer, wait_video, purpose, attempt
                )
            except NoMediaError:
                if attempt == SESSION_ATTEMPTS:
                    raise
                continue
            return

    async def _async_start_attempt(
        self,
        station: Station,
        viewer: bool,
        wait_video: bool,
        purpose: str,
        attempt: int,
    ) -> None:
        """One session start; the last attempt waits for video without retry."""
        entry = self._journal.session(station.id, purpose)
        if attempt > 1:
            entry.update(attempt=attempt)
        # The state of the cloud connection when the session starts.
        entry.update(cloud_connected=self._runtime.connected)
        if self._last_rx is not None:
            entry.update(cloud_rx_age_s=round(time.monotonic() - self._last_rx, 1))
        bridge = self._bridge
        assert bridge is not None
        watch = bridge.watch()
        retry = attempt < SESSION_ATTEMPTS
        # Only the publisher connection of this session goes in its entry.
        self._publisher_trace()
        try:
            await self._async_start_session(
                station, viewer, wait_video, entry, watch, retry
            )
        except NoMediaError as err:
            self._close_entry(entry, watch, "no_media", detail=str(err))
            raise
        except Go2RtcError as err:
            # "No video received" tells how far the session got.
            result = "failed: Go2RtcError"
            if str(err).startswith("No video received"):
                result = "no_video"
            self._close_entry(entry, watch, result, detail=str(err))
            raise
        except asyncio.CancelledError:
            self._close_entry(entry, watch, "interrupted")
            raise
        except Exception as err:
            self._close_entry(entry, watch, f"failed: {type(err).__name__}")
            raise
        # Commands do not wait for the video of their session.
        result = "negotiated"
        if wait_video:
            result = "video"
        self._close_entry(entry, watch, result)

    def _publisher_trace(self) -> dict[str, Any] | None:
        """What the last publisher connection did, once."""
        publishers = getattr(self._runtime, "publishers", None)
        if publishers is None:
            return None
        trace: dict[str, Any] | None = publishers.take_trace()
        return trace

    def _listen(self, offer: str) -> None:
        """Count the packets of this session start on the wire, when asked to.

        The probe only listens: whatever happens to it, the session starts
        the same.
        """
        if not self._runtime.entry.options.get(CONF_PACKET_PROBE, False):
            return
        try:
            self._wire_fields()
            self._probe = PacketProbe.listen(offer)
        except Exception:
            _LOGGER.debug("Packet probe not started", exc_info=True)

    def _wire_fields(self, answered: float | None = None) -> dict[str, Any]:
        """Stop the packet probe; what it counted, for the journal."""
        probe, self._probe = self._probe, None
        if probe is None:
            return {}
        try:
            probe.close()
            return probe.report(answered)
        except Exception:
            _LOGGER.debug("Packet probe not reported", exc_info=True)
            return {}

    def _close_entry(
        self, entry: SessionEntry, watch: SessionWatch, result: str, **fields: Any
    ) -> None:
        """Outcome of a session start, with its timings."""
        if result not in ("video", "negotiated"):
            entry.mark("failed_s")
        bridge = self._bridge
        times = bridge.ingest_times() if bridge is not None else None
        answered: float | None = None
        if times is not None and entry.since(times[0]) >= 0:
            fields.update(offer_s=entry.since(times[0]), answer_s=entry.since(times[1]))
            answered = times[1]
        if watch.polls:
            fields.update(watch.as_dict())
        if (publisher := self._publisher_trace()) is not None:
            fields.update(publisher=publisher)
        fields.update(self._wire_fields(answered))
        entry.result(result, **fields)
        if result == "no_media":
            _LOGGER.warning(
                "Camera session received nothing, starting another one: %s",
                entry.as_dict(),
            )
        elif result.startswith(("no_video", "failed")):
            # Every failure, with all its record: problems are reported once
            # per kind, the log keeps each one.
            _LOGGER.warning("Camera session failed: %s", entry.as_dict())

    async def _async_start_session(
        self,
        station: Station,
        viewer: bool,
        wait_video: bool,
        entry: SessionEntry,
        watch: SessionWatch,
        retry: bool = False,
    ) -> None:
        bridge = self._bridge
        assert bridge is not None
        client: Any = self._runtime.client
        if self._continuous is None:
            self._continuous = await bridge.async_relay_supported()
        # Renewed sessions only reach viewers through the relay. Image-only
        # sessions are renewed too, so that a viewer can join them.
        renew = self._continuous
        negotiations = 0

        async def negotiate(offer: str) -> str:
            """Push each session of the live view, and note the renewals."""
            nonlocal negotiations
            if not negotiations:
                self._listen(offer)
            answer = await bridge.async_ingest(offer)
            negotiations += 1
            entry.update(negotiations=negotiations)
            if negotiations > 1:
                entry.note(f"renewal {negotiations} negotiated")
                self._renewal = (time.monotonic(), negotiations)
            return answer

        async with self._runtime.session_lock:
            # The station may have started ringing while waiting for the lock.
            self._check_not_ringing(station)
            # Never the video of the previous session, possibly of another
            # station, as the image or the start of this one's live view.
            await bridge.async_reset_stream()
            if renew:
                await bridge.async_ensure_relay()
            live = client.live_monitor(negotiate, station.id, renew=renew)
            # While the station answers, this start is never interrupted: a
            # session it starts anyway would keep the station busy.
            self._starting = (station.id, viewer)
            self._starting_entry = entry
            self.async_notify()
            entry.mark("request_s")
            try:
                await live.__aenter__()
            finally:
                self._starting = None
                self._starting_entry = None
        entry.mark("negotiated_s")
        self._live = live
        self._live_station = station.id
        self._entry = entry
        self._renewal = None
        self.async_notify()
        self._watch = self._runtime.entry.async_create_background_task(
            self._hass, self._async_watch(live, renew), f"{DOMAIN} live session"
        )
        if not wait_video:
            return
        # Counted from the answer of this session, now that it is known.
        if (times := bridge.ingest_times()) is not None:
            watch.origin = times[1]
        try:
            await self._async_wait_video(bridge, watch, retry)
        except NoMediaError:
            await self._async_stop(cause="no_media")
            raise
        except Go2RtcError:
            await self._async_stop(cause="no_video")
            raise
        entry.mark("video_s")

    @staticmethod
    async def _async_wait_video(
        bridge: Go2RtcBridge, watch: SessionWatch, retry: bool
    ) -> None:
        """Wait for the video; with ``retry``, give up early if nothing came."""
        if not retry or MEDIA_WAIT >= VIDEO_TIMEOUT:
            await bridge.async_wait_video(VIDEO_TIMEOUT, watch=watch)
            return
        try:
            await bridge.async_wait_video(MEDIA_WAIT, watch=watch)
        except Go2RtcError as err:
            if not watch.media:
                raise NoMediaError(str(err)) from err
            # Media but no video yet: the session works, give it its time.
            await bridge.async_wait_video(VIDEO_TIMEOUT - MEDIA_WAIT, watch=watch)

    async def _async_watch(self, live: Any, renew: bool) -> None:
        """Stop when the session ends, or when renewing it failed."""
        while True:
            if not (live.running if renew else live.session is not None):
                break
            await self._async_follow_renewal()
            await asyncio.sleep(SESSION_POLL)
        if self._live is live:
            if renew:
                _LOGGER.warning("The live view stopped: %s", live.error)
            entry = self._entry
            if entry is not None and (error := getattr(live, "error", None)):
                entry.note(f"renewal gave up: {type(error).__name__}")
            await self._async_stop(notice="live_ended")

    async def _async_follow_renewal(self) -> None:
        """Note in the journal whether video came back after a renewal."""
        renewal, entry, bridge = self._renewal, self._entry, self._bridge
        if renewal is None or entry is None or bridge is None:
            return
        negotiated, number = renewal
        since = time.monotonic() - negotiated
        try:
            back = await bridge.async_newest_video()
        except Go2RtcError:
            return
        if back:
            entry.note(f"video back {since:.1f} s after renewal {number}")
        elif since > VIDEO_TIMEOUT:
            report = await bridge.async_video_report()
            entry.note(f"no video {since:.0f} s after renewal {number} ({report})")
        else:
            return
        if self._renewal is renewal:
            self._renewal = None

    async def _async_stop(
        self, *, notice: str | None = None, cause: str | None = None
    ) -> None:
        """Close the session; ``cause`` tells why in the journal."""
        why = cause or notice or "released"
        self._cancel_stopper()
        live, self._live = self._live, None
        self._live_station = None
        entry, self._entry = self._entry, None
        self._renewal = None
        watch, self._watch = self._watch, None
        if watch is not None and watch is not asyncio.current_task():
            watch.cancel()
        viewers, self._viewers = self._viewers, {}
        self._users = max(0, self._users - len(viewers))
        message = STOP_MESSAGES.get(notice or "", "")
        if notice == "live_ended" and self._continuous:
            message = LIVE_STOPPED
        for session_id, (viewer, send_message) in viewers.items():
            self._stop_following(session_id)
            if notice is not None:
                send_message(WebRTCError(notice, message))
            if record := self._viewer_entries.pop(session_id, None):
                record.mark("closed_s")
                record.result(f"stopped: {why}")
            await viewer.async_close()
        if entry is not None:
            entry.end(why)
        if live is not None:
            self.async_notify()
            with contextlib.suppress(Exception):
                await live.__aexit__(None, None, None)

    def _cancel_stopper(self) -> None:
        stopper, self._stopper = self._stopper, None
        if stopper is not None and stopper is not asyncio.current_task():
            stopper.cancel()

    async def _async_stop_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        # From here on, a new user must not cancel the session being closed.
        self._stopper = None
        if self._users == 0:
            await self._async_stop(cause="unused")

    async def async_acquire(
        self, station: Station, viewer: bool = False, wait_video: bool = True
    ) -> None:
        """Use the live session of the station, starting it if needed.

        Called with the media lock held. A session kept for a returning viewer
        of another station is stopped first; one with viewers, or a call, is
        never taken over (``MediaBusyError``).
        """
        if self.live_on(station.id):
            # Joining a running session opens no new one, even while ringing.
            self._users += 1
            self._cancel_stopper()
            return
        self._check_not_ringing(station)
        if self.live:
            if self._users or self._call_session is not None:
                raise MediaBusyError("Another entrance station is monitored")
            await self._async_stop(cause="another_station")
        self._users += 1
        try:
            await self._async_start(station, viewer, wait_video)
        except BaseException:
            await self.async_release()
            raise

    def _command_hold(self) -> bool:
        return self._live is not None and time.monotonic() < self._command_until

    async def async_command(
        self, stations: list[Station], send: Callable[[], Awaitable[None]]
    ) -> None:
        """Send an output command through the shared monitoring session.

        An open session (live view, image, previous command) carries it at
        once: the outputs belong to the monitor, whatever the station. Else a
        session is opened on the first station that accepts, without waiting
        for its video. It is then kept ``COMMAND_HOLD`` seconds, so that the
        next presses (stop, close a gate) are immediate.
        """
        self._commands += 1
        self.async_notify()
        try:
            async with self._lock:
                if self._call_session is not None:
                    await send()
                    return
                if self._live is not None:
                    await self._async_command_in(send)
                    return
                error: AiphoneJoError | None = None
                for station in stations:
                    try:
                        await self.async_acquire(station, wait_video=False)
                    except (StationBusyError, StationRingingError) as err:
                        error = err
                        continue
                    await self._async_command_in(send, acquired=True)
                    return
                assert error is not None
                raise error
        finally:
            self._commands -= 1
            self.async_notify()

    async def _async_command_in(
        self, send: Callable[[], Awaitable[None]], acquired: bool = False
    ) -> None:
        """Send through the open session, then keep it for the next presses."""
        if not acquired:
            self._users += 1
            self._cancel_stopper()
        try:
            await send()
        finally:
            self._command_until = time.monotonic() + COMMAND_HOLD
            self._cancel_stopper()
            await self.async_release(COMMAND_HOLD)

    async def async_release(self, grace: float = 0) -> None:
        """Stop using the live session; it stops with its last user.

        With ``grace``, the session is kept that many seconds for a new user.
        """
        self._users = max(0, self._users - 1)
        if self._users or self._live is None:
            return
        if grace <= 0:
            await self._async_stop()
        elif self._stopper is None:
            self._stopper = self._runtime.entry.async_create_background_task(
                self._hass, self._async_stop_later(grace), f"{DOMAIN} live grace"
            )

    async def async_shutdown(self) -> None:
        """Stop everything (unload)."""
        self._wire_fields()
        self._users = 0
        self._call_session = None
        self._call_station = None
        await self._async_stop(cause="unload")
        await self._async_close_call_stream()
        server, self._talk_server = self._talk_server, None
        if server is not None:
            await server.async_stop()
        self._journal.stop_capture()
        await self._journal.async_flush()
        await self._images.async_flush()

    # ------------------------------------------------------------- calls

    async def async_prepare_call(self, notice: str = "call_started") -> None:
        """Free the monitoring session for a call; live viewers are told why."""
        await self._async_stop(notice=notice)

    @property
    def talk_enabled(self) -> bool:
        """True when talking to the visitor is enabled in the options."""
        return bool(self._runtime.entry.options.get(CONF_CALL_TALK, False))

    @property
    def talk(self) -> Callable[[SendOffer], Awaitable[None]] | None:
        """Talk-path callback for the call being answered, if any."""
        return self._talk.async_talk if self._talk is not None else None

    async def _async_open_talk(self, bridge: Go2RtcBridge) -> TalkPath | None:
        try:
            if self._talk_server is None:
                server = TalkServer()
                await server.async_start()
                self._talk_server = server
        except OSError as err:
            _LOGGER.warning("Talking is unavailable: %s", err)
            return None
        return TalkPath(self._talk_server, bridge, bridge.call_stream)

    async def async_call_negotiator(self) -> Callable[[str], Awaitable[str]]:
        """Create the call stream for an answered call; returns its SDP negotiator."""
        bridge = self._bridge
        if not self.available or bridge is None:
            raise Go2RtcError("Video is unavailable")
        await self._async_close_call_stream()
        sources = [PLACEHOLDER_SOURCE]
        if self.talk_enabled and (talk := await self._async_open_talk(bridge)):
            self._talk = talk
            sources.append(talk.source)
        stream = bridge.call_stream
        self._call_stream = stream
        await bridge.async_create_stream(stream, *sources)

        async def negotiate(offer: str) -> str:
            return await bridge.async_ingest(offer, stream)

        return negotiate

    def async_attach_call(self, session: Any, station_id: int | None = None) -> None:
        """The call stream is fed by an answered call of the station."""
        self._call_session = session
        self._call_station = station_id
        self.async_notify()

    async def _async_close_call_stream(self) -> None:
        talk, self._talk = self._talk, None
        if talk is not None:
            await talk.async_close()
        stream, self._call_stream = self._call_stream, None
        bridge = self._bridge
        if stream is not None and bridge is not None:
            with contextlib.suppress(Go2RtcError):
                await bridge.async_delete_stream(stream)

    async def async_end_call(self) -> None:
        """The call ended (or could not be answered): close its stream."""
        if self._call_session is not None:
            self._call_session = None
            self._call_station = None
            self.async_notify()
            await self._async_stop(notice="call_ended")
        await self._async_close_call_stream()

    # ------------------------------------------------------- ring images

    async def async_ring_image(self, call: Any, limit: float) -> bytes:
        """Image of the visitor while a call rings, without answering it.

        An answered call is read from its stream. Otherwise the ringing call's
        session is taken over just long enough to receive its video (no
        READY, REPLY, reject nor hang-up), then left with LEAVE_USER only, so
        the call keeps ringing everywhere and can still be answered.
        """
        bridge = self._bridge
        if not self.available or bridge is None:
            raise Go2RtcError("Video is unavailable")
        lock = self._runtime.session_lock
        # Named in the error when the time runs out.
        step = "waiting for another session to end"
        session: Any = None
        try:
            async with asyncio.timeout(limit):
                # Waits for an answer in progress, whose stream is then read.
                await lock.acquire()
        except TimeoutError as err:
            raise _timeout(limit, step) from err
        try:
            if self._call_session is not None and self._call_stream is not None:
                stream = self._call_stream
                lock.release()
                lock = None
                async with asyncio.timeout(limit):
                    step = "waiting for the call's video"
                    await bridge.async_wait_video(limit, stream=stream)
                    step = "reading the image"
                    image = await bridge.async_frame(stream)
            else:
                if self._live is not None:
                    if self._viewers:
                        raise MediaBusyError("A live view is open")
                    # The ring goes first: a session for camera images (or
                    # kept for a returning viewer) gives way to the visitor.
                    _LOGGER.debug("Image session left for the visitor's image")
                    await self._async_stop(cause="ring_image")
                client: Any = self._runtime.client
                stream = bridge.ring_stream
                async with asyncio.timeout(limit):
                    step = "joining the call"
                    session = await client.answer_call(call)
                    await bridge.async_create_stream(stream, PLACEHOLDER_SOURCE)
                    step = "negotiating the call's video"
                    offer = await session.request_offer()
                    await session.send_answer(await bridge.async_ingest(offer, stream))
                    step = "waiting for the call's video"
                    await bridge.async_wait_video(limit, stream=stream)
                    step = "reading the image"
                    image = await bridge.async_frame(stream)
        except TimeoutError as err:
            raise _timeout(limit, step) from err
        finally:
            try:
                if session is not None:
                    await self._async_leave_ring_fully(session, bridge)
            finally:
                if lock is not None:
                    lock.release()
        if call.term_id is not None:
            self._store(call.term_id, image)
        return image

    async def _async_leave_ring_fully(self, session: Any, bridge: Go2RtcBridge) -> None:
        """Leave the call before the locks are released, even if cancelled again."""
        leave = asyncio.ensure_future(self._async_leave_ring(session, bridge))
        cancelled = False
        while not leave.done():
            try:
                await asyncio.shield(leave)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    @staticmethod
    async def _async_leave_ring(session: Any, bridge: Go2RtcBridge) -> None:
        # Never reject nor hang up: that would end the call for every phone.
        # withdraw() is public since library 0.4.1.
        leave = getattr(session, "withdraw", None) or session._withdraw
        try:
            await leave()
        except AiphoneJoError as err:
            _LOGGER.debug("Leaving the ringing call failed: %s", err)
        with contextlib.suppress(Go2RtcError):
            await bridge.async_delete_stream(bridge.ring_stream)

    # ------------------------------------------------------------ images

    async def async_image(self, station: Station) -> bytes | None:
        """Image of the station, refreshed when older than the refresh interval.

        Home Assistant gives up on a camera image after 10 seconds, about the
        time a monitoring session takes to start. So the refresh runs in the
        background: a camera that has an image returns it at once while the
        refresh serves the next request (during a live view of its station, it
        waits a few seconds for a frame of it, never until Home Assistant gives
        up), and a camera without any image waits for the refresh, which still
        completes if Home Assistant gives up.
        """
        requested = time.monotonic()
        if not self.available or self._bridge is None:
            return self._answer_image(
                station.id, self.cached_image(station.id), requested
            )
        cached = self.cached_image(station.id)
        if cached is not None and self._keep(station.id):
            return self._answer_image(station.id, cached, requested)
        task = self._refreshes.get(station.id)
        if task is None or task.done():
            task = self._runtime.entry.async_create_background_task(
                self._hass, self._async_refresh(station), f"{DOMAIN} camera image"
            )
            self._refreshes[station.id] = task
        if cached is not None and not self.live_on(station.id):
            return self._answer_image(station.id, cached, requested)
        try:
            if cached is None:
                image = await asyncio.shield(task)
            else:
                # A frame of the live view, unless it comes too late.
                async with asyncio.timeout(CACHED_IMAGE_WAIT):
                    image = await asyncio.shield(task)
        except TimeoutError:
            return self._answer_image(station.id, cached, requested)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and not (current and current.cancelling()):
                # Interrupted by a live view of another station.
                return self._answer_image(
                    station.id, self.cached_image(station.id), requested
                )
            # Home Assistant stopped waiting (10 seconds): it shows no image.
            self._journal.image(station.id, IMAGE_GAVE_UP, time.monotonic() - requested)
            raise
        return self._answer_image(
            station.id,
            image,
            requested,
            fresh=image is not None and image is not cached,
        )

    def _answer_image(
        self,
        station_id: int,
        image: bytes | None,
        requested: float,
        fresh: bool = False,
    ) -> bytes | None:
        """Record what the camera answers to an image request, and how fast."""
        answer = IMAGE_CACHED
        if image is None:
            answer = IMAGE_NONE
        elif fresh:
            answer = IMAGE_FRESH
        self._journal.image(station_id, answer, time.monotonic() - requested)
        return image

    def _interrupt_refreshes(self, keep: int) -> None:
        """Interrupt the image refreshes of other stations: a live view goes first.

        A refresh whose station is answering the monitoring request is not
        interrupted: it gives way as soon as it has the answer. The refresh of
        the viewer's own station goes on: the viewer joins its session.
        """
        starting = self._starting[0] if self._starting else None
        for station_id, task in self._refreshes.items():
            if station_id in (keep, starting) or task.done():
                # A start waiting for the station's answer gives way as soon
                # as it has it (see _async_refresh).
                continue
            _LOGGER.debug("Image of station %s left for a live view", station_id)
            task.cancel()

    async def _async_refresh(self, station: Station) -> bytes | None:
        """New image of the station, or its last one when none can be taken.

        While the session serves another station (live view or call), or while
        the station rings, the last image is kept. A camera without any image
        yet first waits a little for the session to be free.
        """
        bridge = self._bridge
        assert bridge is not None
        await self._async_wait_first_image(station.id)
        if self._keep(station.id):
            return self.cached_image(station.id)
        async with self._lock:
            if self._keep(station.id):
                return self.cached_image(station.id)
            try:
                if self.live_on(station.id):
                    stream = self._viewer_stream
                    if stream == bridge.relay and not self._viewers:
                        # go2rtc only feeds the relay while a viewer reads it.
                        # In a session kept without one (for a viewer coming
                        # back, for the next commands), its video never comes:
                        # waiting for it held the lock, and a viewer coming
                        # back meanwhile waited behind it.
                        _LOGGER.debug("Last camera image kept: nobody reads the relay")
                        return self.cached_image(station.id)
                    await bridge.async_wait_video(LIVE_IMAGE_WAIT, stream=stream)
                    image = await bridge.async_frame(stream)
                else:
                    await self.async_acquire(station)
                    entry = self._entry
                    try:
                        if self._viewer_waits_for_another(station.id):
                            # Started while a live view of another station
                            # waited: leave at once, keep the last image.
                            _LOGGER.debug("Image left for a live view: %s", station.id)
                            return self.cached_image(station.id)
                        image = await bridge.async_frame()
                        if entry is not None:
                            entry.mark("image_s")
                    finally:
                        # A viewer of the same station waiting meanwhile joins
                        # this session instead of opening a new one.
                        grace = VIEWER_GRACE if self._waiting_viewers else 0
                        await self.async_release(grace)
            except (MediaBusyError, StationRingingError) as err:
                _LOGGER.debug("Last camera image kept: %s", err)
                return self.cached_image(station.id)
            except AiphoneJoError as err:
                # Refused (busy), no answer...: the station rests a while.
                self._note_refused(station.id)
                self._image_failed(station.id, err)
                return self.cached_image(station.id)
            except Go2RtcError as err:
                self._image_failed(station.id, err)
                return self.cached_image(station.id)
            self._refused.pop(station.id, None)
            self._store(station.id, image)
            self._journal.image_taken(station.id)
            return image

    def _image_failed(self, station_id: int, err: Exception) -> None:
        """No new image: reported once per kind of error, always journaled."""
        self._log_error(err)
        self._journal.image_error(station_id, err)
        entry = self._entry
        if entry is not None and self.live_on(station_id):
            entry.note(f"image failed: {type(err).__name__}: {err}")

    def _viewer_waits_for_another(self, station_id: int) -> bool:
        return any(waiting != station_id for waiting in self._waiting_stations)

    # ----------------------------------------------------------- viewers

    async def _async_acquire_for_viewer(self, station: Station) -> None:
        """Start or join the station's session for a viewer.

        Image refreshes queued before the viewer skip their session, and those
        of other stations give way. A busy station is asked again a few times,
        since a session that is closing frees it within seconds.
        """
        for attempt in range(LIVE_BUSY_RETRIES + 1):
            if attempt:
                await asyncio.sleep(LIVE_BUSY_DELAY)
            self._waiting_viewers += 1
            self._waiting_stations.append(station.id)
            try:
                self._interrupt_refreshes(station.id)
                await self._lock.acquire()
            finally:
                self._waiting_viewers -= 1
                self._waiting_stations.remove(station.id)
            try:
                await self.async_acquire(station, viewer=True)
            except StationBusyError:
                if attempt == LIVE_BUSY_RETRIES:
                    raise
                _LOGGER.debug("Station %s busy, live view retried", station.id)
            else:
                self._refused.pop(station.id, None)
                return
            finally:
                self._lock.release()

    async def async_open_viewer(
        self,
        station: Station | None,
        session_id: str,
        offer_sdp: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        """Connect a browser to the live view of the station."""
        bridge = self._bridge
        if not self.available or bridge is None or station is None:
            send_message(WebRTCError("unavailable", "The camera is unavailable."))
            return
        record = self._journal.viewer(station.id)
        self._opening.add(session_id)
        try:
            await self._async_open_viewer(
                bridge, station, session_id, offer_sdp, send_message, record
            )
        except BaseException as err:
            record.result(f"failed: {type(err).__name__}")
            raise
        finally:
            self._opening.discard(session_id)
            self._left_early.discard(session_id)

    async def _async_open_viewer(
        self,
        bridge: Go2RtcBridge,
        station: Station,
        session_id: str,
        offer_sdp: str,
        send_message: WebRTCSendMessage,
        record: ViewerEntry,
    ) -> None:
        def refuse(code: str, message: str) -> None:
            """Tell the browser why, and keep it in the journal."""
            send_message(WebRTCError(code, message))
            record.result(f"error: {code}")

        # Joins the session of its station when one runs, else starts one.
        session = "started"
        if self.live_on(station.id):
            session = "joined"
        record.update(session=session)
        try:
            await self._async_acquire_for_viewer(station)
        except StationRingingError:
            refuse("station_ringing", STATION_RINGING)
            return
        except MediaBusyError:
            refuse("camera_busy", CAMERA_BUSY)
            return
        except StationBusyError as err:
            self._note_refused(station.id)
            self._log_error(err)
            refuse("station_busy", STATION_BUSY)
            return
        except ResponseTimeoutError as err:
            self._note_refused(station.id)
            self._log_error(err)
            refuse("station_no_answer", STATION_NO_ANSWER)
            return
        except (AiphoneJoError, Go2RtcError) as err:
            self._log_error(err)
            reason = type(err).__name__
            refuse("live_failed", f"The live view could not start ({reason}).")
            return
        entry = self._entry
        if session_id in self._left_early:
            # The browser left while the session started: nobody watches it.
            record.result("left_early")
            await self.async_release(VIEWER_GRACE)
            return

        def on_message(message: dict[str, Any]) -> None:
            kind, value = message.get("type"), message.get("value")
            if kind == "webrtc/answer" and isinstance(value, str):
                record.mark("answered_s")
                send_message(WebRTCAnswer(value))
            elif kind == "webrtc/candidate" and isinstance(value, str):
                send_message(WebRTCCandidate(RTCIceCandidateInit(value)))
            elif kind == "error":
                record.update(go2rtc_error=True)
                send_message(WebRTCError("go2rtc_error", str(value)))

        try:
            viewer = await bridge.async_open_viewer(on_message, self._viewer_stream)
        except Go2RtcError as err:
            self._log_error(err)
            await self.async_release()
            refuse("live_failed", "The live view could not start.")
            return
        if session_id in self._left_early:
            record.result("left_early")
            await viewer.async_close()
            await self.async_release(VIEWER_GRACE)
            return
        self._viewers[session_id] = (viewer, send_message)
        self._viewer_entries[session_id] = record
        self.async_notify()
        await viewer.async_send("webrtc/offer", offer_sdp)
        record.mark("ready_s")
        record.result("watching")
        if entry is not None:
            entry.note(f"viewer {session} ({len(self._viewers)} watching)")
        self._viewer_follows[session_id] = (
            self._runtime.entry.async_create_background_task(
                self._hass,
                self._async_follow_viewer(bridge, session_id, record),
                f"{DOMAIN} viewer journal",
            )
        )

    async def _async_follow_viewer(
        self, bridge: Go2RtcBridge, session_id: str, record: ViewerEntry
    ) -> None:
        """Keep what go2rtc sends the viewers while this one watches."""
        while session_id in self._viewers:
            await asyncio.sleep(VIEWER_POLL)
            if session_id not in self._viewers:
                return
            sent = await bridge.async_viewers_state(self._viewer_stream)
            record.update(sent=sent)
            record.mark("sent_s")

    def _stop_following(self, session_id: str) -> None:
        follow = self._viewer_follows.pop(session_id, None)
        if follow is not None and follow is not asyncio.current_task():
            follow.cancel()

    async def async_viewer_candidate(self, session_id: str, candidate: str) -> None:
        """Forward a browser ICE candidate."""
        if entry := self._viewers.get(session_id):
            await entry[0].async_send("webrtc/candidate", candidate)

    async def async_close_viewer(self, session_id: str) -> None:
        """A browser left the live view."""
        if session_id in self._opening:
            # Its live view is still starting: dropped once started.
            self._left_early.add(session_id)
            return
        if entry := self._viewers.pop(session_id, None):
            self._stop_following(session_id)
            self.async_notify()
            record = self._viewer_entries.pop(session_id, None)
            bridge = self._bridge
            if record is not None and bridge is not None:
                # What go2rtc sent the viewers, read before this one is closed;
                # the browser may already have left go2rtc: what was read while
                # it watched is kept.
                sent = await bridge.async_viewers_state(self._viewer_stream)
                record.mark("closed_s")
                if "sent" not in record.data:
                    record.update(sent=sent)
                record.result("left", sent_at_close=sent)
            if (session := self._entry) is not None:
                session.note(f"viewer left ({len(self._viewers)} watching)")
            await entry[0].async_close()
            await self.async_release(VIEWER_GRACE)

    def async_notify(self) -> None:
        """Refresh entity states (which camera is streaming)."""
        entry_id = self._runtime.entry.entry_id
        async_dispatcher_send(self._hass, f"{DOMAIN}_{entry_id}_update")
