"""Journal of the camera sessions, images and viewers, for the diagnostics.

A camera problem is hard to tell from the outside: the same blank image comes
from a station that sent no video, an image go2rtc could not make, a session
used by another station, or Home Assistant giving up after ten seconds. What
happened is kept here, in memory only, and shown in the diagnostics: every
session start with its steps and what followed (images, viewers, renewals,
how it ended), every live view opened by a browser, and what each camera
answered to the image requests.

Nothing here identifies the installation: no address, no session identifier,
only station numbers, durations and fixed words.
"""

from __future__ import annotations

import logging
import time
from collections import Counter, deque
from typing import Any

from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# Session starts and live views kept, and events kept for each session.
SESSIONS = 60
VIEWERS = 40
EVENTS = 30

# Fields of a session, in the order of its steps: lock and stream ready, offer
# received from the relay, answered by go2rtc, session negotiated, what go2rtc
# saw of it, first video packets, first image, then how it ended.
SESSION_KEYS = (
    "station_id",
    "purpose",
    "started_at",
    "result",
    "request_s",
    "offer_s",
    "answer_s",
    "negotiated_s",
    "seen_s",
    "last_seen_s",
    "path",
    "path_s",
    "video_s",
    "failed_s",
    "detail",
    "polls",
    "slowest_poll_s",
    "image_s",
    "negotiations",
    "end",
    "ended_s",
    "events",
    "events_dropped",
)
# Fields of a live view: whether it joined a running session or started one,
# when its offer was handed to go2rtc and answered, what go2rtc sent the
# viewers of the stream, when it was closed.
VIEWER_KEYS = (
    "station_id",
    "opened_at",
    "result",
    "session",
    "ready_s",
    "answered_s",
    "go2rtc_error",
    "sent",
    "closed_s",
)

# What a camera answered to an image request.
IMAGE_FRESH = "fresh"
IMAGE_CACHED = "cached"
IMAGE_NONE = "none"
IMAGE_GAVE_UP = "gave_up"


class _Entry:
    """Timed record: fields, and seconds since it started."""

    keys: tuple[str, ...] = ()
    label = ""

    def __init__(self, station_id: int, at_key: str, **fields: Any) -> None:
        self._started = time.monotonic()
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

    def __init__(self, station_id: int, purpose: str) -> None:
        super().__init__(station_id, "started_at", purpose=purpose, result="starting")
        self._events: list[str] = []

    def note(self, text: str) -> None:
        """Keep something that happened during the session, with its time."""
        _LOGGER.debug("Camera session of %s: %s", self.data["station_id"], text)
        if len(self._events) < EVENTS:
            self._events.append(f"{self.elapsed():.1f} s {text}")
            self.data["events"] = list(self._events)
        else:
            self.data["events_dropped"] = self.data.get("events_dropped", 0) + 1

    def end(self, reason: str) -> None:
        """The session was closed: when and why."""
        if "end" in self.data:
            return
        self.data["end"] = reason
        self.mark("ended_s")
        self.log()


class ViewerEntry(_Entry):
    """One live view opened by a browser."""

    keys = VIEWER_KEYS
    label = "Camera viewer"

    def __init__(self, station_id: int) -> None:
        super().__init__(station_id, "opened_at", result="starting")


class CameraJournal:
    """What the cameras did since the integration started."""

    def __init__(self) -> None:
        """Initialize."""
        self._sessions: deque[SessionEntry] = deque(maxlen=SESSIONS)
        self._viewers: deque[ViewerEntry] = deque(maxlen=VIEWERS)
        self._images: dict[int, Counter[str]] = {}
        self._image_errors: dict[int, dict[str, Any]] = {}
        self._fresh_at: dict[int, str] = {}

    def session(self, station_id: int, purpose: str) -> SessionEntry:
        """Record a session start."""
        entry = SessionEntry(station_id, purpose)
        self._sessions.append(entry)
        return entry

    def viewer(self, station_id: int) -> ViewerEntry:
        """Record a live view opened by a browser."""
        entry = ViewerEntry(station_id)
        self._viewers.append(entry)
        return entry

    def image(self, station_id: int, answer: str) -> None:
        """Count what a camera answered to an image request."""
        self._images.setdefault(station_id, Counter())[answer] += 1

    def image_taken(self, station_id: int) -> None:
        """A new image of the station was taken."""
        self._fresh_at[station_id] = dt_util.now().isoformat()

    def image_error(self, station_id: int, err: Exception) -> None:
        """Keep the last reason no new image could be taken."""
        self._image_errors[station_id] = {
            "at": dt_util.now().isoformat(),
            "error": f"{type(err).__name__}: {err}",
        }

    def sessions(self) -> list[dict[str, Any]]:
        """Session starts, oldest first."""
        return [entry.as_dict() for entry in self._sessions]

    def viewers(self) -> list[dict[str, Any]]:
        """Live views opened by browsers, oldest first."""
        return [entry.as_dict() for entry in self._viewers]

    def images(self) -> dict[str, dict[str, Any]]:
        """Per station: answers to image requests, last image, last error."""
        stations = sorted({*self._images, *self._image_errors, *self._fresh_at})
        report: dict[str, dict[str, Any]] = {}
        for station_id in stations:
            answers = self._images.get(station_id, Counter())
            entry: dict[str, Any] = {
                "requests": sum(answers.values()),
                **{
                    key: answers[key]
                    for key in (IMAGE_FRESH, IMAGE_CACHED, IMAGE_NONE, IMAGE_GAVE_UP)
                },
            }
            if station_id in self._fresh_at:
                entry["last_image_at"] = self._fresh_at[station_id]
            if station_id in self._image_errors:
                entry["last_error"] = self._image_errors[station_id]
            report[str(station_id)] = entry
        return report
