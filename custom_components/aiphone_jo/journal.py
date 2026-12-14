"""Journal of the camera sessions, images and viewers, for the diagnostics.

A camera problem is hard to tell from the outside: the same blank image comes
from a station that sent no video, an image go2rtc could not make, a session
used by another station, or Home Assistant giving up after ten seconds. What
happened is kept here and shown in the diagnostics, so that a single
diagnostics file explains a problem without asking for another test:

- every session start: its steps, what go2rtc saw of it over time, the
  signalling of the Aiphone cloud for it, the image, the renewals, the
  viewers, why and when it ended;
- every image request and what the camera answered, with its duration;
- every live view opened by a browser;
- the warnings of this integration and of Home Assistant's go2rtc.

The journal is written to a private store, so it survives a restart of Home
Assistant. Nothing in it identifies the installation: no address, no session
identifier, only station numbers, durations, message ids and fixed words.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter, deque
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
# Seconds between a change and its write to disk.
SAVE_DELAY = 10.0

# Session starts, live views, image requests and log lines kept, and events
# and signalling messages kept for each session.
SESSIONS = 60
VIEWERS = 40
IMAGE_REQUESTS = 80
LOG_LINES = 80
EVENTS = 40
SIGNALS = 40
# Characters kept of a log line.
LOG_LINE = 400

# Fields of a session, in the order of its steps: context at the start, lock
# and stream ready, publisher connection opened with the session (as the
# official app does), offer received from the relay, answered by go2rtc,
# session negotiated, what go2rtc saw of it, first video packets, first image,
# then how it ended, what the packet probe counted on the wire when it is
# enabled, and what happened meanwhile.
SESSION_KEYS = (
    "station_id",
    "purpose",
    "attempt",
    # Written by 0.4.23 only (third session), kept for its stored entries.
    "encryption",
    "started_at",
    "before_restart",
    "result",
    "idle_s",
    "cloud_connected",
    "cloud_rx_age_s",
    "request_s",
    "publisher",
    "offer_s",
    "answer_s",
    "negotiated_s",
    "seen_s",
    "last_seen_s",
    "path",
    "path_s",
    "media_s",
    "video_s",
    "failed_s",
    "detail",
    "polls",
    "slowest_poll_s",
    "loop_lag_s",
    "image_s",
    "negotiations",
    "end",
    "ended_s",
    "timeline",
    "probe",
    "wire",
    "signals",
    "signals_dropped",
    "events",
    "events_dropped",
)
# Fields of a live view: whether it joined a running session or started one,
# when its offer was handed to go2rtc and answered, what go2rtc sent the
# viewers of the stream (last read while watching, and when; then when it was
# closed, often after go2rtc already dropped the viewer), when it was closed.
VIEWER_KEYS = (
    "station_id",
    "opened_at",
    "before_restart",
    "result",
    "session",
    "ready_s",
    "answered_s",
    "go2rtc_error",
    "sent",
    "sent_s",
    "sent_at_close",
    "closed_s",
)

# What a camera answered to an image request.
IMAGE_FRESH = "fresh"
IMAGE_CACHED = "cached"
IMAGE_NONE = "none"
IMAGE_GAVE_UP = "gave_up"
IMAGE_ANSWERS = (IMAGE_FRESH, IMAGE_CACHED, IMAGE_NONE, IMAGE_GAVE_UP)

# Loggers whose warnings are kept: this integration, and Home Assistant's
# go2rtc, which logs the warnings and errors of the go2rtc process.
CAPTURED_LOGGERS = ("custom_components.aiphone_jo", "homeassistant.components.go2rtc")

# Masked in the kept log lines: addresses, e-mails, long identifiers.
_SCRUB = (
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[email]"),
    (re.compile(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b"), "[mac]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "[address]"),
    # IPv6: eight groups, or "::" (never a time such as 15:11:30).
    (
        re.compile(
            r"\[?(?:\b(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}\b"
            r"|(?:\b[0-9a-fA-F]{1,4})?(?::[0-9a-fA-F]{1,4}){0,6}::"
            r"(?:[0-9a-fA-F]{1,4}\b(?::[0-9a-fA-F]{1,4}\b){0,6})?)\]?(?::\d+)?"
        ),
        "[address]",
    ),
    (re.compile(r"\b[A-Za-z0-9_-]{24,}\b"), "[id]"),
    (re.compile(r"(?i)\b(?:wss?|https?|rtsps?|webrtc)://\S+"), "[url]"),
)


def scrub(text: str) -> str:
    """A log line without addresses, e-mails, URLs nor long identifiers."""
    for pattern, mask in _SCRUB:
        text = pattern.sub(mask, text)
    return text[:LOG_LINE]


class _Entry:
    """Timed record: fields, and seconds since it started."""

    keys: tuple[str, ...] = ()
    label = ""

    def __init__(
        self,
        station_id: int,
        at_key: str,
        changed: Callable[[], None],
        **fields: Any,
    ) -> None:
        self._started = time.monotonic()
        self._changed = changed
        self.data: dict[str, Any] = {
            "station_id": station_id,
            at_key: dt_util.now().isoformat(),
            **fields,
        }

    def elapsed(self) -> float:
        """Seconds since the record started."""
        return round(time.monotonic() - self._started, 1)

    def since(self, moment: float) -> float:
        """Seconds between the start of the record and a monotonic time."""
        return round(moment - self._started, 1)

    def mark(self, step: str) -> None:
        """Note when a step was reached."""
        self.data[step] = self.elapsed()

    def update(self, **fields: Any) -> None:
        """Set fields."""
        self.data.update(fields)

    def result(self, result: str, **fields: Any) -> None:
        """Set the outcome, and log it."""
        self.data.update(fields, result=result)
        self.log()
        self._changed()

    def as_dict(self) -> dict[str, Any]:
        """Fields in the order of the steps."""
        return {key: self.data[key] for key in self.keys if key in self.data}

    def log(self) -> None:
        """One debug line with the whole record."""
        _LOGGER.debug("%s: %s", self.label, self.as_dict())


class SessionEntry(_Entry):
    """One session start of the cameras, and what followed until it ended."""

    keys = SESSION_KEYS
    label = "Camera session"

    def __init__(
        self,
        station_id: int,
        purpose: str,
        changed: Callable[[], None],
        ended: Callable[[], None],
    ) -> None:
        super().__init__(
            station_id, "started_at", changed, purpose=purpose, result="starting"
        )
        self._ended = ended

    def _append(self, key: str, limit: int, text: str) -> None:
        items: list[str] = self.data.setdefault(key, [])
        if len(items) < limit:
            items.append(f"{self.elapsed():.1f} s {text}")
        else:
            dropped = f"{key}_dropped"
            self.data[dropped] = self.data.get(dropped, 0) + 1

    def note(self, text: str) -> None:
        """Keep something that happened during the session, with its time."""
        _LOGGER.debug("Camera session of %s: %s", self.data["station_id"], text)
        self._append("events", EVENTS, text)

    def signal(self, text: str) -> None:
        """Keep a signalling message of the Aiphone cloud for this session."""
        _LOGGER.debug("Camera session of %s: %s", self.data["station_id"], text)
        self._append("signals", SIGNALS, text)

    @property
    def ended(self) -> bool:
        """True once the session was closed."""
        return "end" in self.data

    def end(self, reason: str) -> None:
        """The session was closed: when and why."""
        if self.ended:
            return
        self.data["end"] = reason
        self.mark("ended_s")
        self.log()
        self._ended()
        self._changed()


class ViewerEntry(_Entry):
    """One live view opened by a browser."""

    keys = VIEWER_KEYS
    label = "Camera viewer"

    def __init__(self, station_id: int, changed: Callable[[], None]) -> None:
        super().__init__(station_id, "opened_at", changed, result="starting")


class _LogCapture(logging.Handler):
    """Keeps the warnings of the captured loggers, scrubbed."""

    def __init__(self, lines: deque[dict[str, Any]], changed: Callable[[], None]):
        super().__init__(logging.WARNING)
        self._lines = lines
        self._changed = changed

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                error = record.exc_info[1]
                message += f" ({type(error).__name__}: {error})"
            self._lines.append(
                {
                    "at": dt_util.utc_from_timestamp(record.created).isoformat(),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": scrub(message),
                }
            )
            self._changed()
        except Exception:
            self.handleError(record)


class CameraJournal:
    """What the cameras did, kept across restarts."""

    def __init__(self, hass: HomeAssistant | None = None, entry_id: str = "") -> None:
        """Initialize; without ``hass``, the journal is not stored (tests)."""
        self._hass = hass
        self._store: Store[dict[str, Any]] | None = None
        if hass is not None and entry_id:
            self._store = _store(hass, entry_id)
        self._sessions: deque[SessionEntry | dict[str, Any]] = deque(maxlen=SESSIONS)
        self._viewers: deque[ViewerEntry | dict[str, Any]] = deque(maxlen=VIEWERS)
        self._requests: deque[dict[str, Any]] = deque(maxlen=IMAGE_REQUESTS)
        self._log: deque[dict[str, Any]] = deque(maxlen=LOG_LINES)
        self._images: dict[int, Counter[str]] = {}
        self._image_errors: dict[int, dict[str, Any]] = {}
        self._fresh_at: dict[int, str] = {}
        self._last_end: float | None = None
        self._capture: _LogCapture | None = None

    # ------------------------------------------------------------ storage

    async def async_load(self) -> None:
        """Restore what was kept before the last restart."""
        if self._store is None:
            return
        data = await self._store.async_load() or {}

        def restored(items: Any) -> list[dict[str, Any]]:
            return [
                {**item, "before_restart": True}
                for item in items or []
                if isinstance(item, dict)
            ]

        self._sessions.extend(restored(data.get("sessions")))
        self._viewers.extend(restored(data.get("viewers")))
        self._requests.extend(restored(data.get("image_requests")))
        self._log.extend(restored(data.get("log")))

    @callback
    def _changed(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self._data, SAVE_DELAY)

    def _data(self) -> dict[str, Any]:
        return {
            "sessions": self.sessions(),
            "viewers": self.viewers(),
            "image_requests": self.image_requests(),
            "log": self.log(),
        }

    async def async_flush(self) -> None:
        """Write now (unload)."""
        if self._store is not None:
            await self._store.async_save(self._data())

    # ------------------------------------------------------------ capture

    def start_capture(self) -> None:
        """Keep the warnings of this integration and of go2rtc."""
        if self._capture is not None:
            return
        self._capture = _LogCapture(self._log, self._changed)
        for name in CAPTURED_LOGGERS:
            logging.getLogger(name).addHandler(self._capture)

    def stop_capture(self) -> None:
        """Stop keeping the warnings."""
        capture, self._capture = self._capture, None
        if capture is not None:
            for name in CAPTURED_LOGGERS:
                logging.getLogger(name).removeHandler(capture)

    # ------------------------------------------------------------ records

    def session(self, station_id: int, purpose: str) -> SessionEntry:
        """Record a session start, with the time since the previous one ended."""
        entry = SessionEntry(station_id, purpose, self._changed, self._session_ended)
        if self._last_end is not None:
            entry.update(idle_s=round(time.monotonic() - self._last_end))
        self._sessions.append(entry)
        self._changed()
        return entry

    def _session_ended(self) -> None:
        self._last_end = time.monotonic()

    def viewer(self, station_id: int) -> ViewerEntry:
        """Record a live view opened by a browser."""
        entry = ViewerEntry(station_id, self._changed)
        self._viewers.append(entry)
        return entry

    def image(self, station_id: int, answer: str, took: float | None = None) -> None:
        """Record what a camera answered to an image request, and how fast."""
        self._images.setdefault(station_id, Counter())[answer] += 1
        request: dict[str, Any] = {
            "at": dt_util.now().isoformat(),
            "station_id": station_id,
            "answer": answer,
        }
        if took is not None:
            request["took_s"] = round(took, 1)
        self._requests.append(request)

    def image_taken(self, station_id: int) -> None:
        """A new image of the station was taken."""
        self._fresh_at[station_id] = dt_util.now().isoformat()

    def image_error(self, station_id: int, err: Exception) -> None:
        """Keep the last reason no new image could be taken."""
        self._image_errors[station_id] = {
            "at": dt_util.now().isoformat(),
            "error": f"{type(err).__name__}: {err}",
        }

    # ------------------------------------------------------------ reports

    def sessions(self) -> list[dict[str, Any]]:
        """Session starts, oldest first."""
        return [_as_dict(entry) for entry in self._sessions]

    def viewers(self) -> list[dict[str, Any]]:
        """Live views opened by browsers, oldest first."""
        return [_as_dict(entry) for entry in self._viewers]

    def image_requests(self) -> list[dict[str, Any]]:
        """Last image requests, oldest first."""
        return [dict(request) for request in self._requests]

    def log(self) -> list[dict[str, Any]]:
        """Last warnings of this integration and of go2rtc, oldest first."""
        return [dict(line) for line in self._log]

    def images(self) -> dict[str, dict[str, Any]]:
        """Per station: answers to image requests, last image, last error."""
        stations = sorted({*self._images, *self._image_errors, *self._fresh_at})
        report: dict[str, dict[str, Any]] = {}
        for station_id in stations:
            answers = self._images.get(station_id, Counter())
            entry: dict[str, Any] = {
                "requests": sum(answers.values()),
                **{key: answers[key] for key in IMAGE_ANSWERS},
            }
            if station_id in self._fresh_at:
                entry["last_image_at"] = self._fresh_at[station_id]
            if station_id in self._image_errors:
                entry["last_error"] = self._image_errors[station_id]
            report[str(station_id)] = entry
        return report


def _as_dict(entry: _Entry | dict[str, Any]) -> dict[str, Any]:
    return entry.as_dict() if isinstance(entry, _Entry) else dict(entry)


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(
        hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.camera_journal", private=True
    )


async def async_remove_journal_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the stored journal (integration removed)."""
    await _store(hass, entry_id).async_remove()
