"""Relay publisher connection opened with ``STA_RELAY_REQ`` (30001), as the official app does.

The official JO app (``jp.co.aiphone.josmartphone``) does not send a placeholder
offer with ``STA_RELAY_REQ``. It creates a real media session (self-signed
certificate, ICE credentials, local candidates), sends its SDP offer (PCMU
audio, ``sendonly``) with ``STA_RELAY_REQ``, applies the relay's answer carried
by ``STA_RELAY_REP`` (31001), and completes ICE then the DTLS handshake
(within 13 s) **before** sending ``MNT_REQ`` (23021). It only listens for DTLS
(it never starts the handshake): the relay is the DTLS client. On failure the
app clears its request queue, so ``MNT_REQ`` is never sent.

:class:`AiortcRelayPublisher` reproduces that connection with aiortc (``media``
extra). The offer keeps the app's SDP layout (see
:func:`aiphone_jo.messages.sdp.build_relay_sdp`) with aiortc's real ICE
credentials, certificate fingerprint, candidates and SSRC. No audio is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any

from .exceptions import MediaUnavailableError, PublisherError
from .messages.sdp import build_relay_sdp
from .sdp import _rename

try:
    from aiortc import (
        RTCConfiguration,
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
    )
except ImportError as err:  # pragma: no cover - exercised through the caller
    raise MediaUnavailableError(
        "The relay publisher requires aiortc: pip install 'aiphone-jo[media]'."
    ) from err

_LOGGER = logging.getLogger(__name__)

# The app gives the publisher connection 13 s before MNT_REQ.
STEP_TIMEOUT = 13.0
# Media id of the audio section in the app's SDP layout.
RELAY_AUDIO_MID = "audio"

_AUDIO_SECTION = re.compile(r"^m=audio (?P<port>\d+) ", re.MULTILINE)
_CONNECTION = re.compile(r"^c=IN IP4 (?P<address>\S+)\s*$", re.MULTILINE)
_UFRAG = re.compile(r"^a=ice-ufrag:(?P<value>\S+)\s*$", re.MULTILINE)
_PWD = re.compile(r"^a=ice-pwd:(?P<value>\S+)\s*$", re.MULTILINE)
_FINGERPRINT = re.compile(r"^a=fingerprint:(?P<value>sha-256 \S+)\s*$", re.MULTILINE)
_CANDIDATE = re.compile(r"^a=(?P<value>candidate:.+?)\s*$", re.MULTILINE)
_SSRC = re.compile(r"^a=ssrc:(?P<value>\d+) ", re.MULTILINE)
_MID = re.compile(r"^a=mid:(?P<value>\S+)\s*$", re.MULTILINE)
_SETUP = re.compile(r"^a=setup:(?P<value>\S+)\s*$", re.MULTILINE)


def _first(pattern: re.Pattern[str], sdp: str, name: str) -> str:
    match = pattern.search(sdp)
    if match is None:
        raise PublisherError(f"Local SDP without {name}.")
    return match["value"]


class AiortcRelayPublisher:
    """One publisher connection to the relay, for one monitoring session.

    Implements the publisher interface used by
    :class:`~aiphone_jo.client.AiphoneJoClient` (``publisher_factory``):
    :meth:`offer`, :meth:`connect`, :meth:`close`. :attr:`trace` records what
    happened (answer ``a=setup``, ICE and DTLS durations, final states) for
    diagnostics.
    """

    def __init__(self, *, step_timeout: float = STEP_TIMEOUT) -> None:
        self._step_timeout = step_timeout
        self._pc: RTCPeerConnection | None = None
        self._mid: str | None = None
        self.trace: dict[str, Any] = {}

    async def offer(self) -> str:
        """Create the peer connection and return the offer in the app's SDP layout."""
        await self.close()
        # No STUN/TURN: like the app, only local candidates (the relay is ICE-lite).
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self._pc = pc
        transceiver = pc.addTransceiver("audio", direction="sendonly")
        pcmu = [
            codec
            for codec in RTCRtpSender.getCapabilities("audio").codecs
            if codec.mimeType.lower() == "audio/pcmu"
        ]
        transceiver.setCodecPreferences(pcmu)
        # aiortc gathers every candidate before setLocalDescription returns.
        await pc.setLocalDescription(await pc.createOffer())
        local = pc.localDescription.sdp
        self._mid = _first(_MID, local, "a=mid")
        port_match = _AUDIO_SECTION.search(local)
        address_match = _CONNECTION.search(local)
        ssrc_match = _SSRC.search(local)
        candidates = [match["value"] for match in _CANDIDATE.finditer(local)]
        if not candidates:
            raise PublisherError("No local ICE candidate.")
        self.trace = {"candidates": len(candidates)}
        return build_relay_sdp(
            fingerprint=_first(_FINGERPRINT, local, "a sha-256 fingerprint"),
            ufrag=_first(_UFRAG, local, "a=ice-ufrag"),
            pwd=_first(_PWD, local, "a=ice-pwd"),
            candidates=candidates,
            port=int(port_match["port"]) if port_match else 9,
            address=address_match["address"] if address_match else "0.0.0.0",  # noqa: S104
            audio_codecs=(1, 0),
            video_codecs=(0, 0),
            direction="sendonly",
            ssrc=int(ssrc_match["value"]) if ssrc_match else None,
        )

    async def connect(self, answer: str) -> None:
        """Apply the relay's answer (31001), then wait for ICE and DTLS.

        Both steps together get :data:`STEP_TIMEOUT` seconds, as in the app.
        Raises :class:`PublisherError` when a step fails or times out.
        """
        pc = self._pc
        if pc is None or self._mid is None:
            raise PublisherError("connect() called before offer().")
        setup = _SETUP.search(answer)
        self.trace["answer_setup"] = setup["value"] if setup else None
        started = time.monotonic()
        ice_done = asyncio.Event()
        dtls_done = asyncio.Event()
        failed: list[str] = []

        def on_ice() -> None:
            state = pc.iceConnectionState
            if state in ("completed", "connected"):
                ice_done.set()
            elif state in ("failed", "closed"):
                failed.append(f"ICE {state}")
                ice_done.set()
                dtls_done.set()

        def on_connection() -> None:
            state = pc.connectionState
            if state == "connected":
                ice_done.set()
                dtls_done.set()
            elif state in ("failed", "closed"):
                failed.append(f"connection {state}")
                ice_done.set()
                dtls_done.set()

        pc.on("iceconnectionstatechange", on_ice)
        pc.on("connectionstatechange", on_connection)
        try:
            await pc.setRemoteDescription(
                RTCSessionDescription(
                    sdp=_rename(answer, {RELAY_AUDIO_MID: self._mid}), type="answer"
                )
            )
        except Exception as err:
            raise PublisherError(f"Relay answer refused: {err}") from err
        on_ice()
        on_connection()
        deadline = asyncio.get_running_loop().time() + self._step_timeout
        for step, event in (("ICE", ice_done), ("DTLS", dtls_done)):
            try:
                async with asyncio.timeout_at(deadline):
                    await event.wait()
            except TimeoutError as err:
                self._record(started)
                raise PublisherError(
                    f"{step} not completed within {self._step_timeout} s."
                ) from err
            if failed:
                self._record(started)
                raise PublisherError(f"{step} failed ({failed[0]}).")
            self.trace[f"{step.lower()}_s"] = round(time.monotonic() - started, 3)
        self._record(started)

    def _record(self, started: float) -> None:
        pc = self._pc
        if pc is not None:
            self.trace["ice_state"] = pc.iceConnectionState
            self.trace["state"] = pc.connectionState
        self.trace.setdefault("elapsed_s", round(time.monotonic() - started, 3))

    async def close(self) -> None:
        """Close the peer connection (idempotent)."""
        pc, self._pc = self._pc, None
        if pc is not None:
            with contextlib.suppress(Exception):
                await pc.close()
