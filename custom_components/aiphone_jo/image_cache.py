"""Last image of each camera, kept across restarts of Home Assistant.

After a restart a camera has no image until its first session gives one,
which takes longer than Home Assistant waits for it when the other camera's
session goes first or a session gets no video: the entity picture stays
empty. The last image of each station is written to a private store, so the
cameras show it from the start, while a new one is taken.
"""

from __future__ import annotations

import base64
import binascii
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
# Seconds between a new image and its write to disk: images are refreshed
# every refresh interval while a dashboard shows them.
SAVE_DELAY = 60.0


class ImageCache:
    """Last image of each station, and when it was taken (monotonic clock)."""

    def __init__(self, hass: HomeAssistant | None = None, entry_id: str = "") -> None:
        """Initialize; without ``hass``, the images are not stored (tests)."""
        self._store: Store[dict[str, Any]] | None = None
        if hass is not None and entry_id:
            self._store = _store(hass, entry_id)
        self._images: dict[int, tuple[bytes, float]] = {}
        # Stations whose image comes from before the restart.
        self.restored: set[int] = set()

    def get(self, station_id: int) -> tuple[bytes, float] | None:
        """Image of the station and when it was taken, if any."""
        return self._images.get(station_id)

    def items(self) -> list[tuple[int, tuple[bytes, float]]]:
        """Every station's image."""
        return list(self._images.items())

    def __setitem__(self, station_id: int, value: tuple[bytes, float]) -> None:
        """Keep an image (taken now, or aged by a test)."""
        self._images[station_id] = value
        self.restored.discard(station_id)
        if self._store is not None:
            self._store.async_delay_save(self._data, SAVE_DELAY)

    def __getitem__(self, station_id: int) -> tuple[bytes, float]:
        """Image of the station and when it was taken."""
        return self._images[station_id]

    async def async_load(self) -> None:
        """Restore the images kept before the restart, with their age."""
        if self._store is None:
            return
        data = await self._store.async_load() or {}
        now_wall, now = time.time(), time.monotonic()
        for key, item in (data.get("images") or {}).items():
            try:
                station_id = int(key)
                image = base64.b64decode(item["jpeg"], validate=True)
                taken = float(item["taken"])
            except (KeyError, TypeError, ValueError, binascii.Error):
                _LOGGER.debug("Stored image of station %s unreadable, ignored", key)
                continue
            if image:
                age = max(0.0, now_wall - taken)
                self._images[station_id] = (image, now - age)
                self.restored.add(station_id)

    @callback
    def _data(self) -> dict[str, Any]:
        now_wall, now = time.time(), time.monotonic()
        return {
            "images": {
                str(station_id): {
                    "jpeg": base64.b64encode(image).decode(),
                    "taken": now_wall - (now - taken),
                }
                for station_id, (image, taken) in self._images.items()
            }
        }

    async def async_flush(self) -> None:
        """Write now (unload)."""
        if self._store is not None and self._images:
            await self._store.async_save(self._data())


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(
        hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.camera_images", private=True
    )


async def async_remove_image_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the stored images (integration removed)."""
    await _store(hass, entry_id).async_remove()
