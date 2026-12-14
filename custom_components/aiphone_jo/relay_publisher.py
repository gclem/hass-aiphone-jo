"""Publisher connection of each monitoring session, opened as the official app does.

The app sends a real offer with ``STA_RELAY_REQ`` (30001) and completes ICE
then DTLS with the relay's answer before ``MNT_REQ`` (23021). The library does
the same with :class:`AiortcRelayPublisher`; this keeps what the last one did
(answer ``a=setup``, ICE and DTLS durations, final state) for the journal.
Nothing in it identifies the installation: no address, only counts, durations
and fixed words.
"""

from __future__ import annotations

from typing import Any

from .vendor.aiphone_jo.publisher import AiortcRelayPublisher


class RelayPublishers:
    """Factory given to the client; remembers the last publisher connection."""

    def __init__(self) -> None:
        """Initialize."""
        self._last: AiortcRelayPublisher | None = None

    def create(self) -> AiortcRelayPublisher:
        """New publisher connection, for one monitoring session."""
        self._last = AiortcRelayPublisher()
        return self._last

    def take_trace(self) -> dict[str, Any] | None:
        """What the last publisher connection did, once (None without one)."""
        last, self._last = self._last, None
        if last is None:
            return None
        return dict(last.trace)
