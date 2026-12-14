"""High-level asyncio client for a paired JO-1MDW.

Behaviour:

* door release: ``STA_RELAY_REQ`` (30001, synthetic SDP, or with
  ``publisher_factory`` a real publisher connection completed first, as the
  official app does) -> ``MNT_REQ`` (23021, RSLT 200) -> ``UNLOCK_REQ`` 26021 /
  ``OUT_OPTION_REQ`` 26121 -> teardown
  ``LEAVE_USER_REQ`` (30031) then ``DISCNCT_REQ`` (23003). Outside a
  monitoring session the station ignores the door commands;
* the station closes monitoring by itself ~60 s after monitor_req (23003): the
  client answers ``LEAVE_USER_REQ`` + ``DISCNCT_REP`` (24003, RSLT 200),
  otherwise the next monitor_req gets 486;
* ring tracking (23001 on the monitor-wide topic, 23004 cancel, 23003 end,
  answers from other phones) and call answering (30011/30012, 24001, 30021,
  24002 -> 25001, 23008) are **experimental**.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import warnings
from collections import OrderedDict, defaultdict
from collections.abc import Awaitable, Callable, Generator, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Any, Protocol, Self

import aiohttp

from .cloud_api import RoomInfo, Terminal, get_room_info
from .const import (
    CALL_RING_TIMEOUT,
    END_SESSION_STEP_TIMEOUT,
    MAX_FRAME_BYTES,
    MONITOR_REPLY_TIMEOUT,
    MQTT_REPLY_TIMEOUT,
    RSLT_BUSY,
    TERM_KIND_ENTRANCE_STATION,
    Mid,
)
from .credentials import CloudCredentials
from .exceptions import (
    AiphoneJoError,
    CallAnsweredElsewhereError,
    CallEndedError,
    CloudAuthError,
    CloudConnectionError,
    CommandRejectedError,
    InvalidCredentialsError,
    InvalidInputError,
    MediaUnavailableError,
    NotConnectedError,
    PublisherError,
    ResponseTimeoutError,
    SessionError,
    StationBusyError,
)
from .frames import Message, body, header, parse_frame
from .live import LiveMonitor, Negotiator, SessionEndCallback
from .messages import (
    CallSignal,
    OutboundMessage,
    build_call_signal,
    build_disconnect_reply,
    build_disconnect_request,
    build_get_lock_status_request,
    build_monitor_request,
    build_out_option_request,
    build_relay_request,
    build_synthetic_relay_sdp,
    build_unlock_request,
)
from .messages.relay import MAX_SDP_LENGTH, RelayCommand
from .models import (
    ACTIVE_CALL_STATUSES,
    AiphoneEvent,
    CallEndReason,
    CallSignalRecord,
    CallStatus,
    CallUpdatedEvent,
    ConnectionStateEvent,
    IncomingCall,
    LockStatus,
    MessageEvent,
    Output,
    RingEvent,
    SessionEndedBy,
    SessionEndedEvent,
    SessionRecord,
    SessionRecordEvent,
    SessionStatus,
)
from .redact import redact
from .transport import MqttConnection, MqttConnectOptions, TransportFactory, aiomqtt_connect

if TYPE_CHECKING:
    from .media import VideoStream

_LOGGER = logging.getLogger(__name__)
_RELAY_OK = frozenset({0, 200})
_SIGNAL_OK = frozenset({0, 200})
_MAX_CALL_SIGNALS = 20
RECONNECT_DELAYS = (5.0, 10.0, 30.0, 60.0, 120.0, 300.0)

Listener = Callable[[AiphoneEvent], None]


class RelayPublisher(Protocol):
    """Publisher connection sent with ``STA_RELAY_REQ`` (30001), as the official app does.

    :meth:`offer` returns the complete SDP offer (ICE gathering finished);
    :meth:`connect` applies the relay's answer (``STA_RELAY_REP`` 31001) and
    returns once ICE and DTLS completed, or raises; :meth:`close` releases it.
    ``trace`` (a dict, optional) is exposed as :attr:`RelaySession.publisher_trace`.
    See :class:`aiphone_jo.publisher.AiortcRelayPublisher`.
    """

    async def offer(self) -> str:
        """Return the SDP offer sent with ``STA_RELAY_REQ``."""

    async def connect(self, answer: str) -> None:
        """Apply the relay's answer and wait for ICE then DTLS."""

    async def close(self) -> None:
        """Release the connection (idempotent)."""


PublisherFactory = Callable[[], RelayPublisher]


@dataclass(slots=True)
class _Waiter:
    mid: str
    cid: str | None
    future: asyncio.Future[Message]


# Monitoring sessions of this client remembered (with their status) to finish
# those left open on the station, also after a restart (restore_sessions).
# Ordinary sessions (closed, ended) are frequent: only the last ones are kept.
# The others (refused, abandoned, cleaned, unfinished) are kept up to
# RECORD_RETENTION, at most MAX_NOTABLE_RECORDS, unfinished ones last.
MAX_ROUTINE_RECORDS = 20
MAX_NOTABLE_RECORDS = 50
RECORD_RETENTION = timedelta(days=15)
ROUTINE_STATUSES = frozenset({SessionStatus.CLOSED, SessionStatus.ENDED})


def _now() -> datetime:
    return datetime.now().astimezone()


def _steps_text(steps: dict[str, Any]) -> str:
    return ", ".join(f"{name} {value}" for name, value in steps.items())


def _rslt(message: Message) -> Any:
    return header(message).get("RSLT")


def _load_media() -> Any:
    try:
        return importlib.import_module("aiphone_jo.media")
    except ImportError as err:
        raise MediaUnavailableError(
            "Video support requires the media extra: pip install 'aiphone-jo[media]'."
        ) from err


def _resolve_output(output: Output | str | int, gate: Output | None) -> Output:
    if gate is not None:
        warnings.warn(
            "The 'gate' keyword is deprecated, use 'output'.", DeprecationWarning, stacklevel=3
        )
        output = gate
    try:
        return Output.coerce(output)
    except ValueError as err:
        raise InvalidInputError(str(err)) from err


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text_or_empty(value: Any, max_length: int = 128) -> str:
    return value[:max_length] if isinstance(value, str) else ""


class RelaySession:
    """Monitoring or call session bound to one relay ``CID``.

    Use :meth:`AiphoneJoClient.monitor` to obtain one. Closing it sends
    ``LEAVE_USER_REQ`` (30031) then ``DISCNCT_REQ`` (23003) unless the station
    already ended it.
    """

    def __init__(self, client: AiphoneJoClient, cid: str, cor_cli_id: str = "") -> None:
        self._client = client
        self.cid = cid
        self.cor_cli_id = cor_cli_id
        self.active = True
        self.ended_by: SessionEndedBy | None = None
        self._released = False
        # Monitoring only: publisher connection of STA_RELAY_REQ (see
        # AiphoneJoClient.publisher_factory) and what it did.
        self.publisher: RelayPublisher | None = None
        self.publisher_trace: dict[str, Any] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    def _require_active(self) -> None:
        if not self.active:
            raise SessionError("The session is no longer active (closed or ended by the station).")

    def _update_correlation(self, reply: Message) -> None:
        # The CLIID of each successful reply is used as PCLIID by the following
        # relay requests.
        cli_id = header(reply).get("CLIID")
        if isinstance(cli_id, str) and cli_id:
            self.cor_cli_id = cli_id

    async def _relay(self, command: RelayCommand, sdp: str | None = None) -> Message:
        self._require_active()
        request = build_relay_request(
            command, self._client.credentials, cid=self.cid, cor_cli_id=self.cor_cli_id, sdp=sdp
        )
        reply = await self._client.request(request, cid=self.cid)
        if _rslt(reply) not in _RELAY_OK:
            raise CommandRejectedError(
                f"{request.label} rejected (RSLT={_rslt(reply)}).",
                mid=request.reply_mid or "",
                rslt=_rslt(reply),
            )
        self._update_correlation(reply)
        return reply

    async def request_offer(self) -> str:
        """``ADD_RCV_USER_REQ`` (30011 -> 31011): return the Janus SDP offer.

        The offer comes from a Janus VideoRoom (ICE-lite, PCMU audio, H264
        video). Answer it with a WebRTC stack, then call :meth:`send_answer`.
        """
        reply = await self._relay(RelayCommand.ADD_RCV_USER)
        sdp = body(reply).get("SDP")
        if not isinstance(sdp, str) or not sdp or len(sdp) > MAX_SDP_LENGTH:
            raise CommandRejectedError(
                "ADD_RCV_USER reply without SDP.", mid=Mid.ADD_RCV_USER_REP, rslt=_rslt(reply)
            )
        return sdp

    async def send_answer(self, sdp: str) -> None:
        """``UPDATE_RCV_USER_REQ`` (30012 -> 31012) with our complete SDP answer."""
        await self._relay(RelayCommand.UPDATE_RCV_USER, sdp)

    async def _output(self, message: OutboundMessage) -> None:
        self._require_active()
        reply = await self._client.request(message)
        if _rslt(reply) != 0:
            raise CommandRejectedError(
                f"{message.label} rejected (RSLT={_rslt(reply)}).",
                mid=message.reply_mid or "",
                rslt=_rslt(reply),
            )

    async def unlock(self) -> None:
        """``UNLOCK_REQ`` 26021 -> 27021: pulse on lock output 1."""
        await self._output(build_unlock_request(self._client.credentials))

    async def out_option(self) -> None:
        """``OUT_OPTION_REQ`` 26121 -> 27121: pulse on lock output 2 (option output)."""
        await self._output(build_out_option_request(self._client.credentials))

    async def open(
        self, output: Output | str | int = Output.UNLOCK, *, gate: Output | None = None
    ) -> None:
        """Pulse a lock output: :attr:`Output.UNLOCK` (1) or :attr:`Output.OPTION` (2).

        ``gate`` is a deprecated alias of ``output``.
        """
        if _resolve_output(output, gate) is Output.UNLOCK:
            await self.unlock()
        else:
            await self.out_option()

    async def close(self) -> dict[str, Any]:
        """End the session: ``LEAVE_USER_REQ`` then ``DISCNCT_REQ`` (REASON 16).

        Each step is attempted even if the previous one failed; the local
        state is always reset. Returns the
        ``RSLT`` (or error text) of each step.
        """
        steps: dict[str, Any] = {}
        if self.active:
            self._client._detach_session(self, SessionEndedBy.CLIENT)
            credentials = self._client.credentials
            try:
                leave = build_relay_request(
                    RelayCommand.LEAVE_USER, credentials, cid=self.cid, cor_cli_id=self.cor_cli_id
                )
                reply = await self._client.request(
                    leave, cid=self.cid, timeout=END_SESSION_STEP_TIMEOUT
                )
                steps["leave"] = _rslt(reply)
            except AiphoneJoError as err:
                steps["leave"] = f"error: {err}"
            try:
                disconnect = build_disconnect_request(credentials, self.cid)
                reply = await self._client.request(
                    disconnect, cid=self.cid, timeout=END_SESSION_STEP_TIMEOUT
                )
                steps["disconnect"] = _rslt(reply)
            except AiphoneJoError as err:
                steps["disconnect"] = f"error: {err}"
            _LOGGER.debug("Session ended by the client: %s", steps)
            if isinstance(self, MonitorSession):
                self._client._set_status(
                    self.cid, SessionStatus.CLOSED, _steps_text(steps), self.cor_cli_id
                )
        self._release()
        return steps

    def _mark_ended(self, by: SessionEndedBy) -> None:
        self.active = False
        self.ended_by = by
        self._drop_publisher()

    def _release(self) -> None:
        self._drop_publisher()
        if not self._released:
            self._released = True
            self._client._release_session(self)

    def _drop_publisher(self) -> None:
        # The publisher connection lives as long as the session.
        publisher, self.publisher = self.publisher, None
        if publisher is not None:
            self._client._spawn(_close_publisher(publisher))


async def _close_publisher(publisher: RelayPublisher) -> None:
    try:
        await publisher.close()
    except Exception:
        _LOGGER.exception("Error while closing the relay publisher connection")


class MonitorSession(RelaySession):
    """Monitoring session opened by :meth:`AiphoneJoClient.monitor`."""

    def __init__(self, client: AiphoneJoClient, cid: str, term_id: int, term_kind: int) -> None:
        super().__init__(client, cid)
        self.term_id = term_id
        self.term_kind = term_kind


class CallSession(RelaySession):
    """**Experimental**: handling of an incoming call.

    Sequence: :meth:`request_offer` /
    :meth:`send_answer` (station video), :meth:`ready` (24001),
    :meth:`add_send_audio` (30021, our microphone), :meth:`reply` (24002),
    then :meth:`start` (23008 RSLT 200) to pick up, or :meth:`reject`.
    :meth:`AiphoneJoClient.answer_call` runs the whole sequence.
    :meth:`withdraw` leaves the relay without answering nor declining.

    ``first_answer`` is ``True`` when the station confirmed (25001) that this
    client answered first, ``False`` when another phone did.
    """

    def __init__(self, client: AiphoneJoClient, call: IncomingCall) -> None:
        super().__init__(client, call.cid, call.station_client_id)
        self.call = call
        self.first_answer: bool | None = None
        self._replied = False

    def _require_active(self) -> None:
        if not self.active and not self.call.active:
            raise _call_ended_error(self.call)
        super()._require_active()

    async def _signal(self, signal: CallSignal) -> Message | None:
        self._require_active()
        message = build_call_signal(
            self._client.credentials, signal, self.cid, call_kind=self.call.call_kind
        )
        if message.reply_mid is None:
            await self._client.publish(message)
            return None
        try:
            return await self._client.request(message, cid=self.cid)
        except ResponseTimeoutError:
            _LOGGER.warning("No %s after %s", message.reply_mid, message.label)
            return None

    async def ready(self) -> None:
        """``READY_NFY`` (24001, CKIND 0)."""
        await self._signal(CallSignal.READY)

    async def add_send_audio(self, sdp: str) -> str:
        """``ADD_SND_USER_REQ`` (30021 -> 31021): send our audio offer, return the answer."""
        reply = await self._relay(RelayCommand.ADD_SND_USER, sdp)
        answer = body(reply).get("SDP")
        return answer if isinstance(answer, str) and len(answer) <= MAX_SDP_LENGTH else ""

    async def reply(self) -> Message | None:
        """``REPLY`` (24002, RSLT 200) -> ``REP_RCV_NFY`` (25001).

        The 25001 names the first client that answered (``PCLIID``): when it
        is another phone, the call ends with
        :attr:`CallEndReason.ANSWERED_ELSEWHERE` and the relay is left.
        """
        self._require_active()
        self._replied = True
        reply = await self._signal(CallSignal.REPLY)
        if reply is not None:
            first = header(reply).get("PCLIID")
            if isinstance(first, str) and first:
                self.first_answer = first == self._client.credentials.client_id
        return reply

    async def _send_talk_offer(self, sdp: str) -> str:
        answer = await self.add_send_audio(sdp)
        if not answer:
            raise CommandRejectedError(
                "ADD_SND_USER reply without SDP.", mid=Mid.ADD_SND_USER_REP, rslt=None
            )
        return answer

    async def start(self) -> bool:
        """``CALL_STA_REQ`` (23008, RSLT 200) -> 24008: pick up. Returns ``True`` if accepted."""
        reply = await self._signal(CallSignal.START)
        if reply is not None and _rslt(reply) in _SIGNAL_OK:
            self._client._set_call_status(self.call, CallStatus.TALKING)
            return True
        return False

    async def close(self) -> dict[str, Any]:
        """Hang up: ``LEAVE_USER_REQ`` then ``DISCNCT_REQ`` (REASON 16)."""
        steps = await super().close()
        self._client._end_call(self.call, CallStatus.ENDED, CallEndReason.ENDED_BY_CLIENT)
        return steps

    async def withdraw(self) -> dict[str, Any]:
        """Leave the relay (``LEAVE_USER_REQ`` 30031 only) without answering or declining.

        No 24001, 24002, 23008 nor 23003 is sent: a call that is still ringing
        keeps ringing on the other phones and can be answered again later. Use
        it, for example, to grab a picture of the visitor with
        :meth:`request_offer` / :meth:`send_answer` while the call rings.
        Errors are logged, the local state is always reset. Returns the
        ``RSLT`` (or error text) of the step.
        """
        steps: dict[str, Any] = {}
        if self.active:
            self._client._detach_session(self, SessionEndedBy.CLIENT)
            leave = build_relay_request(
                RelayCommand.LEAVE_USER,
                self._client.credentials,
                cid=self.cid,
                cor_cli_id=self.cor_cli_id,
            )
            try:
                reply = await self._client.request(
                    leave, cid=self.cid, timeout=END_SESSION_STEP_TIMEOUT
                )
                steps["leave"] = _rslt(reply)
            except AiphoneJoError as err:
                steps["leave"] = f"error: {err}"
                _LOGGER.warning("Incomplete withdrawal from the call: %s", err)
        self._release()
        self._client._check_call_expiry(self.call)
        return steps

    async def _withdraw(self) -> dict[str, Any]:
        """Deprecated alias of :meth:`withdraw`."""
        warnings.warn(
            "CallSession._withdraw() is deprecated, use withdraw().",
            DeprecationWarning,
            stacklevel=2,
        )
        return await self.withdraw()

    async def _abort(self) -> None:
        """Tear down after a failed answer: hang up if the call is ours, else withdraw."""
        if self.active and (self.call.status is CallStatus.TALKING or self.first_answer):
            await self.close()
        else:
            await self.withdraw()

    async def reject(self) -> None:
        """Decline: ``CALL_STA_REQ`` (23008, RSLT 603) then ``LEAVE_USER_REQ``."""
        self._require_active()
        credentials = self._client.credentials
        try:
            await self._client.publish(
                build_call_signal(credentials, CallSignal.REJECT, self.cid, self.call.call_kind)
            )
            await self._client.publish(
                build_relay_request(
                    RelayCommand.LEAVE_USER, credentials, cid=self.cid, cor_cli_id=self.cor_cli_id
                )
            )
        finally:
            self._client._detach_session(self, SessionEndedBy.CLIENT)
            self._client._end_call(self.call, CallStatus.REJECTED, CallEndReason.REJECTED)
            self._release()


def _call_ended_error(call: IncomingCall) -> CallEndedError:
    reason = call.end_reason
    if reason is CallEndReason.ANSWERED_ELSEWHERE:
        return CallAnsweredElsewhereError("Another phone answered the call.", reason)
    label = reason.value if reason is not None else call.status.value
    return CallEndedError(f"The call ended ({label}).", reason)


SendOffer = Callable[[str], Awaitable[str]]
"""Sends our SDP offer for the talk path (30021) and returns the relay's answer (31021)."""

Talk = Callable[[SendOffer], Awaitable[None]]
"""Optional talk-path negotiation of :meth:`AiphoneJoClient.answer_call`."""


class AnswerCall:
    """Returned by :meth:`AiphoneJoClient.answer_call`.

    ``await`` it to get the :class:`CallSession` (close it yourself), or use it
    as ``async with ... as session:`` to have the call hung up (30031 then
    23003) when the block exits.
    """

    def __init__(
        self,
        client: AiphoneJoClient,
        call: IncomingCall | None,
        negotiate: Negotiator | None,
        talk: Talk | None,
    ) -> None:
        self._client = client
        self._call = call
        self._negotiate = negotiate
        self._talk = talk
        self._session: CallSession | None = None

    def __await__(self) -> Generator[Any, None, CallSession]:
        return self._start().__await__()

    async def __aenter__(self) -> CallSession:
        self._session = await self._start()
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    async def _start(self) -> CallSession:
        if self._talk is not None and self._negotiate is None:
            raise InvalidInputError("talk requires negotiate.")
        session = await self._client._engage_call(self._call)
        if self._negotiate is None:
            return session
        try:
            offer = await session.request_offer()
            answer = await self._negotiate(offer)
            await session.send_answer(answer)
            await session.ready()
            if self._talk is not None:
                await self._talk(session._send_talk_offer)
            await session.reply()
            if not await session.start():
                session._require_active()
                raise CommandRejectedError(
                    "CALL_STA_REQ was not accepted.", mid=Mid.CALL_STA_REP, rslt=None
                )
        except BaseException:
            await session._abort()
            raise
        return session


class AiphoneJoClient:
    """Cloud (MQTT) client of one paired JO-1MDW terminal.

    A client certificate can only hold **one** MQTT connection at a time: do
    not run two clients with the same credentials.
    """

    def __init__(
        self,
        credentials: CloudCredentials,
        *,
        session: aiohttp.ClientSession | None = None,
        transport_factory: TransportFactory = aiomqtt_connect,
        auto_reconnect: bool = True,
        reply_timeout: float = MQTT_REPLY_TIMEOUT,
        monitor_reply_timeout: float = MONITOR_REPLY_TIMEOUT,
        ring_timeout: float = CALL_RING_TIMEOUT,
        reconnect_delays: tuple[float, ...] = RECONNECT_DELAYS,
        camera_terminal: Terminal | int | None = None,
        publisher_factory: PublisherFactory | None = None,
    ) -> None:
        if not credentials.send_topic:
            raise InvalidCredentialsError("send_topic is required to send commands.")
        self._credentials = credentials
        self._http = session
        self._transport_factory = transport_factory
        self._auto_reconnect = auto_reconnect
        self._reply_timeout = reply_timeout
        self._monitor_reply_timeout = monitor_reply_timeout
        self._ring_timeout = ring_timeout
        self._reconnect_delays = reconnect_delays or RECONNECT_DELAYS
        self._connection: MqttConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._closing = False
        self._listeners: list[Listener] = []
        self._waiters: list[_Waiter] = []
        self._mid_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._session_lock = asyncio.Lock()
        self._session: RelaySession | None = None
        self._call: IncomingCall | None = None
        self._call_timer: asyncio.TimerHandle | None = None
        self._background: set[asyncio.Task[Any]] = set()
        # Monitoring sessions opened by this client, by CID, with their
        # status. The station may still hold one this client gave up, and
        # refuse every new session (486) until it is closed or its 23003 is
        # answered.
        self._records: OrderedDict[str, SessionRecord] = OrderedDict()
        self._cleanup_tried: set[str] = set()
        self._broadcast_subscribed = False
        self._auth_failed = False
        self.camera_terminal = camera_terminal
        # With a factory, every monitoring session opens a real publisher
        # connection with STA_RELAY_REQ, as the official app does.
        self.publisher_factory = publisher_factory
        self._camera_candidates: tuple[Terminal, ...] | None = None
        self._video_streams: list[Any] = []

    # ------------------------------------------------------------------ state

    @property
    def credentials(self) -> CloudCredentials:
        """Credentials in use."""
        return self._credentials

    @property
    def connected(self) -> bool:
        """``True`` while the MQTT connection is up."""
        return self._connection is not None

    @property
    def auth_failed(self) -> bool:
        """``True`` after the cloud refused this identity (reconnection stopped)."""
        return self._auth_failed

    @property
    def broadcast_subscribed(self) -> bool:
        """``True`` if the broker accepted the monitor-wide (ring) topic."""
        return self._broadcast_subscribed

    @property
    def current_call(self) -> IncomingCall | None:
        """Current (or last seen) incoming call."""
        return self._call

    @property
    def active_session(self) -> RelaySession | None:
        """Open monitoring/call session, if any."""
        return self._session if self._session is not None and self._session.active else None

    def add_listener(self, listener: Listener) -> Callable[[], None]:
        """Register an event callback (called in the event loop); returns an unsubscriber."""
        self._listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return remove

    def _emit(self, event: AiphoneEvent) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                _LOGGER.exception("Error in an aiphone_jo listener")

    # ------------------------------------------------------------- connection

    async def connect(self) -> None:
        """Connect to AWS IoT and subscribe.

        Raises :class:`CloudAuthError` when the identity is refused (pair
        again) and :class:`CloudConnectionError` for other failures.
        """
        self._closing = False
        try:
            await self._open_connection()
        except CloudAuthError:
            self._auth_failed = True
            raise
        self._auth_failed = False

    async def _open_connection(self) -> None:
        credentials = self._credentials
        context = await credentials.async_create_ssl_context()
        topics = [credentials.recv_topic]
        if credentials.broadcast_topic:
            topics.append(credentials.broadcast_topic)
        connection = await self._transport_factory(
            MqttConnectOptions(
                host=credentials.host,
                port=credentials.port,
                client_id=credentials.client_id,
                topics=tuple(topics),
                ssl_context=context,
            )
        )
        if self._closing:
            await connection.close()
            raise CloudConnectionError("Client closed while connecting.")
        self._connection = connection
        broadcast = credentials.broadcast_topic
        self._broadcast_subscribed = bool(broadcast and connection.granted.get(broadcast))
        if broadcast and not self._broadcast_subscribed:
            _LOGGER.warning("Monitor-wide topic refused by the broker: rings may be missed")
        self._reader = asyncio.create_task(self._read_loop(connection), name="aiphone-jo-mqtt")
        _LOGGER.debug("MQTT connected (monitor-wide topic: %s)", self._broadcast_subscribed)
        self._emit(ConnectionStateEvent(True, self._broadcast_subscribed))
        # Sessions left open by a previous run or a lost connection.
        self._cleanup_unfinished("connection")

    async def _read_loop(self, connection: MqttConnection) -> None:
        error: str | None = None
        try:
            async for topic, payload in connection.messages():
                self._handle_payload(topic, payload)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            error = str(err) or type(err).__name__
        if self._connection is connection:
            self._on_connection_lost(error or "connection closed")

    def _on_connection_lost(self, error: str) -> None:
        connection, self._connection = self._connection, None
        self._broadcast_subscribed = False
        if connection is not None:
            self._spawn(connection.close())
        self._fail_waiters(NotConnectedError(f"MQTT connection lost: {error}"))
        if self._session is not None and self._session.active:
            lost = self._session
            self._detach_session(lost, SessionEndedBy.CONNECTION_LOST)
            if isinstance(lost, MonitorSession):
                self._set_status(
                    lost.cid, SessionStatus.ABANDONED, "connection lost", lost.cor_cli_id
                )
        _LOGGER.warning("MQTT connection lost: %s", error)
        self._emit(ConnectionStateEvent(False, False, error))
        if self._auto_reconnect and not self._closing and self._reconnect_task is None:
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        attempt = 0
        try:
            while not self._closing and self._connection is None:
                delay = self._reconnect_delays[min(attempt, len(self._reconnect_delays) - 1)]
                await asyncio.sleep(delay)
                attempt += 1
                try:
                    await self._open_connection()
                except CloudAuthError as err:
                    self._auth_failed = True
                    _LOGGER.warning("MQTT identity refused, reconnection stopped: %s", err)
                    self._emit(ConnectionStateEvent(False, False, str(err), auth_failed=True))
                    return
                except AiphoneJoError as err:
                    _LOGGER.debug("MQTT reconnection attempt %d failed: %s", attempt, err)
        finally:
            self._reconnect_task = None

    async def disconnect(self) -> None:
        """Close the session (if any) and the MQTT connection; stop reconnecting."""
        self._closing = True
        if self._session is not None and self._session.active and self._connection is not None:
            with contextlib.suppress(AiphoneJoError):
                await self._session.close()
        for task in (self._reconnect_task, self._reader):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._reconnect_task = self._reader = None
        if self._call_timer is not None:
            self._call_timer.cancel()
        connection, self._connection = self._connection, None
        self._fail_waiters(NotConnectedError("Client disconnected."))
        if connection is not None:
            await connection.close()
            self._emit(ConnectionStateEvent(False, False, None))
        for task in list(self._background):
            task.cancel()

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ---------------------------------------------------------- send / reply

    async def publish(self, message: OutboundMessage) -> None:
        """Publish an envelope without waiting for a reply."""
        connection = self._connection
        if connection is None:
            raise NotConnectedError("An active MQTT connection is required.")
        _LOGGER.debug("tx %s %s", message.label, redact(message.payload, identifiers=True))
        await connection.publish(message.topic, message.encode())

    async def request(
        self, message: OutboundMessage, *, cid: str | None = None, timeout: float | None = None
    ) -> Message:
        """Publish and wait for ``message.reply_mid`` (and ``CID`` when given).

        Requests expecting the same reply MID are serialized.
        """
        if message.reply_mid is None:
            raise InvalidInputError(f"{message.label} expects no reply.")
        async with self._mid_locks[message.reply_mid]:
            future: asyncio.Future[Message] = asyncio.get_running_loop().create_future()
            waiter = _Waiter(message.reply_mid, cid, future)
            self._waiters.append(waiter)
            try:
                await self.publish(message)
                async with asyncio.timeout(timeout or self._reply_timeout):
                    return await future
            except TimeoutError as err:
                raise ResponseTimeoutError(
                    f"No {message.reply_mid} reply to {message.label} in time.",
                    mid=message.reply_mid,
                ) from err
            finally:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(waiter)

    def _fail_waiters(self, error: BaseException) -> None:
        for waiter in self._waiters:
            if not waiter.future.done():
                waiter.future.set_exception(error)

    def _handle_payload(self, topic: str, payload: bytes) -> None:
        if len(payload) > MAX_FRAME_BYTES:
            _LOGGER.warning("MQTT message too large (%d bytes), ignored", len(payload))
            return
        try:
            message = parse_frame(payload)
        except AiphoneJoError as err:
            # Never dump opaque payloads: they may contain unknown secrets.
            _LOGGER.warning("Invalid MQTT message (%d bytes): %s", len(payload), err)
            return
        _LOGGER.debug("rx %s", redact(message, identifiers=True))
        head = header(message)
        mid, cid = str(head.get("MID")), head.get("CID")
        for waiter in self._waiters:
            if waiter.future.done() or waiter.mid != mid:
                continue
            if waiter.cid and isinstance(cid, str) and cid and cid != waiter.cid:
                continue
            waiter.future.set_result(message)
            break
        else:
            if mid == Mid.MONITOR_REP:
                self._on_late_monitor_reply(message)
        self._emit(MessageEvent(topic, message))
        self._track_call(message, topic)
        if mid == Mid.DISCONNECT_REQ:
            self._on_station_disconnect(message)

    # ---------------------------------------------------------- read commands

    async def get_lock_status(self) -> LockStatus:
        """``GET_LOCK_STATUS_REQ`` (26031 -> 27031); works outside a monitoring session."""
        reply = await self.request(build_get_lock_status_request(self._credentials))
        if _rslt(reply) != 0:
            raise CommandRejectedError(
                f"GET_LOCK_STATUS rejected (RSLT={_rslt(reply)}).",
                mid=Mid.LOCK_STATUS_REP,
                rslt=_rslt(reply),
            )
        return LockStatus.from_body(body(reply))

    async def get_room_info(self) -> RoomInfo:
        """``/getRoomInfo`` over HTTPS (requires the ``session`` given to the constructor)."""
        if self._http is None:
            raise InvalidInputError("An aiohttp ClientSession is required for /getRoomInfo.")
        return await get_room_info(self._http, self._credentials)

    # --------------------------------------------------------------- sessions

    def monitor(
        self, terminal: Terminal | int, term_kind: int = TERM_KIND_ENTRANCE_STATION
    ) -> _MonitorContext:
        """Open a monitoring session on a camera entrance station.

        Use as ``async with client.monitor(terminal) as session:``. Only one
        session exists at a time (waits for the current one). **Triggers a
        real monitoring call on the station** (screen, possibly a tone).
        Raises :class:`StationBusyError` on ``RSLT 486``.
        """
        if isinstance(terminal, Terminal):
            if terminal.id is None or terminal.term_kind is None:
                raise InvalidInputError("The terminal has no id/kind.")
            return _MonitorContext(self, terminal.id, terminal.term_kind)
        return _MonitorContext(self, terminal, term_kind)

    async def start_monitor(
        self, terminal: Terminal | int, term_kind: int = TERM_KIND_ENTRANCE_STATION
    ) -> MonitorSession:
        """Same as :meth:`monitor` without a context manager; call ``close()`` afterwards."""
        return await self.monitor(terminal, term_kind).__aenter__()

    async def start_camera_session(
        self, terminal: Terminal | int | None = None, term_kind: int = TERM_KIND_ENTRANCE_STATION
    ) -> MonitorSession:
        """Open a monitoring session on ``terminal``, :attr:`camera_terminal`, or the first
        camera station of ``/getRoomInfo`` that is not busy.

        Raises :class:`StationBusyError` when every candidate answered 486 and
        :class:`InvalidInputError` when no station is known.
        """
        if terminal is not None:
            return await self.start_monitor(terminal, term_kind)
        if self.camera_terminal is not None:
            return await self.start_monitor(self.camera_terminal, term_kind)
        if self._camera_candidates is None:
            if self._http is None:
                raise InvalidInputError(
                    "No camera station: pass a terminal, set camera_terminal, "
                    "or give the client an aiohttp session for /getRoomInfo."
                )
            self._camera_candidates = (await self.get_room_info()).camera_terminals
        if not self._camera_candidates:
            raise InvalidInputError("/getRoomInfo lists no camera entrance station.")
        busy: StationBusyError | None = None
        for candidate in self._camera_candidates:
            try:
                return await self.start_monitor(candidate)
            except StationBusyError as err:
                busy = err
        if busy is None:
            raise InvalidInputError("No camera entrance station could be monitored.")
        raise busy

    def live_monitor(
        self,
        negotiate: Negotiator,
        terminal: Terminal | int | None = None,
        *,
        on_session_end: SessionEndCallback | None = None,
        renew: bool = True,
    ) -> LiveMonitor:
        """Monitoring with media negotiation, renewed automatically (see :class:`LiveMonitor`).

        ``negotiate(offer_sdp) -> answer_sdp`` is awaited for every new
        session; no media library is required by the core.
        """
        return LiveMonitor(self, negotiate, terminal, on_session_end=on_session_end, renew=renew)

    async def snapshot(
        self, terminal: Terminal | int | None = None, *, timeout: float = 15.0
    ) -> bytes:
        """JPEG image of the entrance station camera (requires the ``media`` extra).

        Reuses the latest frame of an active :meth:`video_stream`; otherwise
        opens a monitoring session, decodes the first complete video frame and
        always closes the session (30031 then 23003). Raises
        :class:`MediaUnavailableError`, :class:`MediaTimeoutError` or
        :class:`StationBusyError`.
        """
        media = _load_media()
        image: bytes = await media.snapshot(self, terminal, timeout=timeout)
        return image

    def video_stream(self, terminal: Terminal | int | None = None) -> VideoStream:
        """Live video of the entrance station (requires the ``media`` extra).

        Use as ``async with client.video_stream() as stream:``; see
        :class:`aiphone_jo.media.VideoStream`.
        """
        media = _load_media()
        stream: VideoStream = media.VideoStream(self, terminal)
        return stream

    async def _open_monitor(self, term_id: int, term_kind: int) -> MonitorSession:
        await self._session_lock.acquire()
        try:
            return await self._start_monitor(term_id, term_kind)
        except BaseException:
            session = self._session
            if session is not None:
                session._mark_ended(SessionEndedBy.CLIENT)
                session._release()
            elif self._session_lock.locked():
                self._session_lock.release()
            raise

    async def _start_monitor(self, term_id: int, term_kind: int) -> MonitorSession:
        credentials = self._credentials
        publisher = self.publisher_factory() if self.publisher_factory is not None else None
        if publisher is None:
            offer = build_synthetic_relay_sdp()
        else:
            try:
                offer = await publisher.offer()
            except BaseException as err:
                await _close_publisher(publisher)
                if isinstance(err, Exception) and not isinstance(err, AiphoneJoError):
                    raise PublisherError(f"Publisher offer failed: {err}") from err
                raise
        # A new session always gets a fresh CID, never an old one.
        start = build_relay_request(RelayCommand.STA_RELAY, credentials, sdp=offer)
        cid = str(start.header["CID"])
        monitor = build_monitor_request(credentials, term_id, term_kind, cid)
        session = MonitorSession(self, cid, term_id, term_kind)
        session.publisher = publisher
        if publisher is not None:
            trace = getattr(publisher, "trace", None)
            session.publisher_trace = trace if isinstance(trace, dict) else {}
        self._session = session
        self._new_record(session)
        reply = await self.request(start, cid=cid)
        if _rslt(reply) not in _RELAY_OK:
            session._mark_ended(SessionEndedBy.CLIENT)
            self._set_status(cid, SessionStatus.REFUSED, f"STA_RELAY_REQ RSLT {_rslt(reply)}")
            raise CommandRejectedError(
                f"STA_RELAY_REQ rejected (RSLT={_rslt(reply)}).",
                mid=Mid.STA_RELAY_REP,
                rslt=_rslt(reply),
            )
        session._update_correlation(reply)
        if publisher is not None:
            await self._connect_publisher(session, publisher, reply)
        try:
            reply = await self.request(monitor, cid=cid, timeout=self._monitor_reply_timeout)
        except (ResponseTimeoutError, asyncio.CancelledError) as err:
            # The station may have started monitoring anyway: full teardown,
            # otherwise it answers 486 to the next MNT_REQ. This includes a
            # caller giving up (cancelled) while waiting. The session stays
            # recorded as abandoned: a reply arriving later, its 23003, a
            # busy answer or the next connection closes it.
            await session.close()
            reason = "no answer" if isinstance(err, ResponseTimeoutError) else "given up"
            self._set_status(cid, SessionStatus.ABANDONED, f"MNT_REQ {reason}")
            _LOGGER.info("Monitoring session %s abandoned (MNT_REQ %s)", cid[-20:], reason)
            raise
        result = _rslt(reply)
        if result not in _SIGNAL_OK:
            # Release the Janus room so that it does not look busy later.
            session._mark_ended(SessionEndedBy.CLIENT)
            with contextlib.suppress(AiphoneJoError):
                await self.publish(
                    build_relay_request(
                        RelayCommand.LEAVE_USER, credentials, cid=cid, cor_cli_id=session.cor_cli_id
                    )
                )
            self._set_status(
                cid, SessionStatus.REFUSED, f"MNT_REQ RSLT {result}", session.cor_cli_id
            )
            if result == RSLT_BUSY:
                self._cleanup_unfinished("busy station")
            error = StationBusyError if result == RSLT_BUSY else CommandRejectedError
            raise error(f"MNT_REQ rejected (RSLT={result}).", mid=Mid.MONITOR_REP, rslt=result)
        session._update_correlation(reply)
        self._set_status(cid, SessionStatus.ACTIVE, cor_cli_id=session.cor_cli_id)
        return session

    async def _connect_publisher(
        self, session: MonitorSession, publisher: RelayPublisher, reply: Message
    ) -> None:
        # The app completes ICE then DTLS with the relay's answer before
        # MNT_REQ; on failure it clears its queue, so MNT_REQ is never sent.
        # The station knows nothing of the session yet: only the relay room
        # is left (LEAVE_USER_REQ), as after a refused MNT_REQ.
        answer = body(reply).get("SDP")
        try:
            if not isinstance(answer, str) or not answer or len(answer) > MAX_SDP_LENGTH:
                raise PublisherError("STA_RELAY_REP without SDP answer.")
            await publisher.connect(answer)
        except BaseException as err:
            session._mark_ended(SessionEndedBy.CLIENT)
            with contextlib.suppress(AiphoneJoError):
                await self.publish(
                    build_relay_request(
                        RelayCommand.LEAVE_USER,
                        self._credentials,
                        cid=session.cid,
                        cor_cli_id=session.cor_cli_id,
                    )
                )
            if isinstance(err, asyncio.CancelledError):
                self._set_status(session.cid, SessionStatus.ABANDONED, "publisher given up")
                raise
            self._set_status(
                session.cid, SessionStatus.REFUSED, f"publisher: {err}", session.cor_cli_id
            )
            _LOGGER.info("Monitoring session %s not started: publisher %s", session.cid[-20:], err)
            if isinstance(err, Exception) and not isinstance(err, AiphoneJoError):
                raise PublisherError(f"Publisher connection failed: {err}") from err
            raise

    async def open_door(
        self,
        output: Output | str | int = Output.UNLOCK,
        terminal: Terminal | int | None = None,
        term_kind: int = TERM_KIND_ENTRANCE_STATION,
        *,
        gate: Output | None = None,
    ) -> None:
        """Pulse a lock output: reuse the open session, or open a short monitoring one.

        ``output`` is :attr:`Output.UNLOCK` (or ``1``: UNLOCK_REQ 26021, output
        1) or :attr:`Output.OPTION` (or ``2``: OUT_OPTION_REQ 26121, option
        output 2); what each output opens depends on the installation. A
        temporary session is always closed (30031 then 23003), even on error.
        ``gate`` is a deprecated alias of ``output``.
        """
        selected = _resolve_output(output, gate)
        current = self.active_session
        if current is not None:
            await current.open(selected)
            return
        if terminal is None:
            raise InvalidInputError("A camera entrance station is required to open a session.")
        async with self.monitor(terminal, term_kind) as session:
            await session.open(selected)

    def answer_call(
        self,
        call: IncomingCall | None = None,
        negotiate: Negotiator | None = None,
        *,
        talk: Talk | None = None,
    ) -> AnswerCall:
        """**Experimental**: answer the ringing call (reuses the ring ``CID``).

        No STA_RELAY_REQ nor monitor_req: the station already opened the
        session. Without ``negotiate``, returns the :class:`CallSession` as
        is, for a manual sequence. With ``negotiate`` (same contract as in
        :meth:`live_monitor`), runs the whole pick-up::

            async with client.answer_call(call, negotiate, talk=talk) as session:
                ...  # talking; leaving the block hangs up

        1. ``ADD_RCV_USER_REQ`` (30011): the relay's offer goes to
           ``negotiate``, whose answer is sent with ``UPDATE_RCV_USER_REQ``
           (30012); then ``READY_NFY`` (24001).
        2. If ``talk`` is given, it is awaited as ``talk(send_offer)``:
           ``send_offer(offer_sdp)`` sends our offer for the talk path
           (``ADD_SND_USER_REQ`` 30021) and returns the relay's answer (31021).
           Without ``talk`` this step is skipped and the station only sends
           media.
        3. ``REPLY`` (24002) -> 25001: raises
           :class:`CallAnsweredElsewhereError` if another phone was first.
        4. ``CALL_STA_REQ`` (23008, RSLT 200) -> 24008: the call is
           :attr:`CallStatus.TALKING`.

        On failure the session is torn down: hung up (30031 then 23003) once
        the call is ours, otherwise only the relay is left (30031) so the
        other phones keep ringing. Raises :class:`CallEndedError` if the call
        ends meanwhile, :class:`SessionError` if no call rings or a session is
        already open.
        """
        return AnswerCall(self, call, negotiate, talk)

    async def _engage_call(self, call: IncomingCall | None) -> CallSession:
        target = call or self._call
        if target is None or target.status is not CallStatus.RINGING:
            raise SessionError("No ringing call.")
        if self._session_lock.locked():
            raise SessionError("A session is already open: close it first.")
        if self._connection is None:
            raise NotConnectedError("An active MQTT connection is required.")
        # The lock is free: acquire() returns without suspending.
        await self._session_lock.acquire()
        target.engaged = True
        session = CallSession(self, target)
        self._session = session
        return session

    def _detach_session(self, session: RelaySession, by: SessionEndedBy) -> None:
        if not session.active:
            return
        session._mark_ended(by)
        if isinstance(session, CallSession):
            session.call.engaged = False
        self._emit(SessionEndedEvent(session.cid, by))

    def _release_session(self, session: RelaySession) -> None:
        if self._session is session:
            self._session = None
        if self._session_lock.locked():
            self._session_lock.release()

    # ------------------------------------------------------- session records

    @property
    def session_history(self) -> list[SessionRecord]:
        """Monitoring sessions opened by this client (copies), oldest first."""
        return [replace(record) for record in self._records.values()]

    def restore_sessions(self, records: Iterable[SessionRecord]) -> None:
        """Give back the records kept before a restart (see :class:`SessionRecord`).

        A session that was starting or active when the previous client
        stopped is considered abandoned: the station may still hold it.
        Unfinished sessions are closed again once connected, or when the
        station answers busy.
        """
        for given in records:
            if given.cid in self._records:
                continue
            record = replace(given)
            self._records[record.cid] = record
            if record.status in (SessionStatus.STARTING, SessionStatus.ACTIVE):
                self._set_status(
                    record.cid,
                    SessionStatus.ABANDONED,
                    f"{record.status.value} when the client stopped",
                )
        self._trim_records()

    def _new_record(self, session: MonitorSession) -> None:
        now = _now()
        self._records[session.cid] = SessionRecord(
            cid=session.cid,
            term_id=session.term_id,
            term_kind=session.term_kind,
            status=SessionStatus.STARTING,
            started_at=now,
            updated_at=now,
        )
        self._trim_records()
        self._emit(SessionRecordEvent(replace(self._records[session.cid])))

    def _trim_records(self) -> None:
        """Keep the history bounded: by age, then by count."""
        oldest = _now() - RECORD_RETENTION
        current = self._session.cid if self._session is not None else None
        for cid in [c for c, r in self._records.items() if r.updated_at < oldest and c != current]:
            del self._records[cid]
        routine = [c for c, r in self._records.items() if r.status in ROUTINE_STATUSES]
        for cid in routine[: max(0, len(routine) - MAX_ROUTINE_RECORDS)]:
            del self._records[cid]
        notable = [c for c, r in self._records.items() if r.status not in ROUTINE_STATUSES]
        excess = len(notable) - MAX_NOTABLE_RECORDS
        if excess <= 0:
            return
        # Resolved ones (refused, cleaned) go first, then the oldest unfinished.
        resolved = [c for c in notable if not self._records[c].unfinished and c != current]
        unfinished = [c for c in notable if self._records[c].unfinished and c != current]
        for cid in (resolved + unfinished)[:excess]:
            del self._records[cid]

    def _set_status(
        self, cid: str, status: SessionStatus, detail: str = "", cor_cli_id: str | None = None
    ) -> None:
        record = self._records.get(cid)
        if record is None:
            return
        record.status = status
        record.detail = detail
        record.updated_at = _now()
        if cor_cli_id:
            record.cor_cli_id = cor_cli_id
        self._emit(SessionRecordEvent(replace(record)))
        self._trim_records()

    def _on_late_monitor_reply(self, message: Message) -> None:
        """Close a session whose MNT_REQ reply came after the caller gave up."""
        head = header(message)
        cid = head.get("CID")
        record = self._records.get(cid) if isinstance(cid, str) else None
        if (
            record is None
            or record.status is not SessionStatus.ABANDONED
            or _rslt(message) not in _SIGNAL_OK
        ):
            return
        cli_id = head.get("CLIID")
        if isinstance(cli_id, str) and cli_id:
            record.cor_cli_id = cli_id
        _LOGGER.info("Monitoring session %s started after it was given up: closing it", record.tag)
        self._cleanup_tried.add(record.cid)
        self._spawn(self._close_unfinished(record.cid, "started late"))

    def _cleanup_unfinished(self, reason: str) -> None:
        """Close again, once each, the sessions the station may still hold.

        A session given up before the station answered may have been started
        afterwards (its DISCNCT answered 481), and keep the station busy.
        """
        current = self._session.cid if self._session is not None else None
        stale = [
            record
            for record in self._records.values()
            if record.unfinished and record.cid != current and record.cid not in self._cleanup_tried
        ]
        if not stale:
            return
        _LOGGER.info(
            "Closing %d unfinished monitoring session(s) (%s): %s",
            len(stale),
            reason,
            ", ".join(record.tag for record in stale),
        )
        for record in stale:
            self._cleanup_tried.add(record.cid)
            self._spawn(self._close_unfinished(record.cid, reason))

    async def _close_unfinished(self, cid: str, reason: str) -> None:
        record = self._records.get(cid)
        if record is None:
            return
        steps: dict[str, Any] = {}
        try:
            leave = build_relay_request(
                RelayCommand.LEAVE_USER, self._credentials, cid=cid, cor_cli_id=record.cor_cli_id
            )
            steps["leave"] = _rslt(
                await self.request(leave, cid=cid, timeout=END_SESSION_STEP_TIMEOUT)
            )
        except AiphoneJoError as err:
            steps["leave"] = f"error: {err}"
        try:
            disconnect = build_disconnect_request(self._credentials, cid)
            steps["disconnect"] = _rslt(
                await self.request(disconnect, cid=cid, timeout=END_SESSION_STEP_TIMEOUT)
            )
        except AiphoneJoError as err:
            steps["disconnect"] = f"error: {err}"
        _LOGGER.info("Monitoring session %s closed again (%s): %s", record.tag, reason, steps)
        if all(isinstance(value, str) for value in steps.values()):
            # Nothing reached the station: tried again after a restart.
            record.detail = f"{reason}: {_steps_text(steps)}"
            return
        self._set_status(cid, SessionStatus.CLEANED, f"{reason}: {_steps_text(steps)}")

    def _on_station_disconnect(self, message: Message) -> None:
        # The station closes monitoring ~60 s after monitor_req with 23003 on the
        # session CID; the expected answer is LEAVE_USER_REQ then DISCNCT_REP
        # RSLT 200. Unanswered, the station refuses every new session (486), so
        # a session of this client that already ended locally (closed, given
        # up) is answered too. Other clients' sessions are left alone.
        session = self._session
        cid = header(message).get("CID")
        if not isinstance(cid, str) or not cid:
            return
        if session is None or not session.active or cid != session.cid:
            record = self._records.get(cid)
            if record is not None and record.status is not SessionStatus.ENDED:
                _LOGGER.info("Answering the end of earlier monitoring session %s", record.tag)
                self._set_status(cid, SessionStatus.ENDED, "ended by the station later")
                self._spawn(self._answer_station_disconnect(cid, record.cor_cli_id))
            return
        cor_cli_id = session.cor_cli_id
        if isinstance(session, MonitorSession):
            self._set_status(cid, SessionStatus.ENDED, "ended by the station")
        self._detach_session(session, SessionEndedBy.STATION)
        if isinstance(session, CallSession):
            self._end_call(session.call, CallStatus.ENDED, CallEndReason.ENDED_BY_STATION)
        self._spawn(self._answer_station_disconnect(session.cid, cor_cli_id))

    async def _answer_station_disconnect(self, cid: str, cor_cli_id: str) -> None:
        try:
            await self.publish(
                build_relay_request(
                    RelayCommand.LEAVE_USER, self._credentials, cid=cid, cor_cli_id=cor_cli_id
                )
            )
            await self.publish(build_disconnect_reply(self._credentials, cid))
        except AiphoneJoError as err:
            _LOGGER.warning("Incomplete cleanup after 23003: %s", err)

    # ------------------------------------------------------------ ring / call

    def _track_call(self, message: Message, topic: str) -> None:
        head = header(message)
        mid, cid = str(head.get("MID")), head.get("CID")
        if mid == Mid.CALL_REQ:
            if not isinstance(cid, str) or not 0 < len(cid) <= 256:
                return
            if self._call and self._call.cid == cid:
                return
            new_call = IncomingCall(
                cid=cid,
                station_client_id=_text_or_empty(head.get("CLIID")),
                display_name=_text_or_empty(head.get("DSP1")),
                display_name_2=_text_or_empty(head.get("DSP2")),
                call_kind=_int_or_none(head.get("CKIND")),
                term_kind=_int_or_none(head.get("TMKIND")),
                term_id=_int_or_none(head.get("TMID")),
                topic=topic,
                ringing_at=datetime.now().astimezone(),
            )
            self._call = new_call
            if self._call_timer is not None:
                self._call_timer.cancel()
            self._call_timer = asyncio.get_running_loop().call_later(
                self._ring_timeout, self._expire_call, new_call
            )
            _LOGGER.info("Ring from entrance station %s", new_call.term_id)
            self._emit(RingEvent(new_call))
            return
        call = self._call
        if call is None or cid != call.cid:
            return
        call.signals.append(
            CallSignalRecord(
                mid,
                _int_or_none(head.get("RSLT")),
                _text_or_empty(head.get("CLIID")) or None,
                datetime.now().astimezone(),
            )
        )
        del call.signals[:-_MAX_CALL_SIGNALS]
        if call.status not in ACTIVE_CALL_STATUSES:
            return
        session = self._session
        engaged = (
            session
            if isinstance(session, CallSession) and session.active and session.cid == cid
            else None
        )
        if mid == Mid.CALL_CANCEL_REQ:
            if engaged is not None:
                self._detach_session(engaged, SessionEndedBy.STATION)
                self._spawn(self._answer_engaged_cancel(call, engaged.cor_cli_id))
            self._end_call(call, CallStatus.CANCELLED, CallEndReason.CANCELLED_BY_STATION)
        elif mid == Mid.DISCONNECT_REQ:
            self._end_call(call, CallStatus.ENDED, CallEndReason.ENDED_BY_STATION)
        elif call.status is CallStatus.RINGING and self._answered_elsewhere(call, head, engaged):
            if engaged is not None:
                self._detach_session(engaged, SessionEndedBy.STATION)
                self._spawn(self._leave_relay(call.cid, engaged.cor_cli_id))
            _LOGGER.info("The call was answered on another phone")
            self._end_call(call, CallStatus.ANSWERED_ELSEWHERE, CallEndReason.ANSWERED_ELSEWHERE)

    def _answered_elsewhere(
        self, call: IncomingCall, head: dict[str, Any], engaged: CallSession | None
    ) -> bool:
        own = self._credentials.client_id
        mid = head.get("MID")
        if mid == Mid.REP_RCV_NFY:
            # 25001 names the first client that answered.
            first = head.get("PCLIID")
            return isinstance(first, str) and bool(first) and first != own
        if mid == Mid.REPLY and head.get("RSLT") == 200:
            # Another phone's REPLY; once ours is sent, the 25001 decides.
            sender = head.get("CLIID")
            if engaged is not None and engaged._replied:
                return False
            return isinstance(sender, str) and sender not in ("", own, call.station_client_id)
        return False

    async def _leave_relay(self, cid: str, cor_cli_id: str) -> None:
        try:
            await self.publish(
                build_relay_request(
                    RelayCommand.LEAVE_USER, self._credentials, cid=cid, cor_cli_id=cor_cli_id
                )
            )
        except AiphoneJoError as err:
            _LOGGER.warning("Incomplete cleanup after an answer elsewhere: %s", err)

    async def _answer_engaged_cancel(self, call: IncomingCall, cor_cli_id: str) -> None:
        # 23004 while engaged: CALL_CANCEL_REP (24004 RSLT 200 REASON 16) then LEAVE_USER.
        try:
            await self.publish(
                build_call_signal(
                    self._credentials, CallSignal.CANCEL_REPLY, call.cid, call.call_kind
                )
            )
            await self.publish(
                build_relay_request(
                    RelayCommand.LEAVE_USER, self._credentials, cid=call.cid, cor_cli_id=cor_cli_id
                )
            )
        except AiphoneJoError as err:
            _LOGGER.warning("Incomplete cleanup after 23004: %s", err)

    def _expire_call(self, call: IncomingCall) -> None:
        if call.status is CallStatus.RINGING and not call.engaged:
            self._end_call(call, CallStatus.EXPIRED, CallEndReason.EXPIRED)

    def _check_call_expiry(self, call: IncomingCall) -> None:
        # The ring timer skips engaged calls: expire on release if it already elapsed.
        elapsed = (datetime.now().astimezone() - call.ringing_at).total_seconds()
        if elapsed >= self._ring_timeout:
            self._expire_call(call)

    def _set_call_status(
        self, call: IncomingCall, status: CallStatus, reason: CallEndReason | None = None
    ) -> None:
        if call.status is not status:
            call.status = status
            self._emit(CallUpdatedEvent(call, reason))

    def _end_call(self, call: IncomingCall, status: CallStatus, reason: CallEndReason) -> None:
        if call.status not in ACTIVE_CALL_STATUSES:
            return
        call.ended_at = datetime.now().astimezone()
        call.end_reason = reason
        if self._call_timer is not None and self._call is call:
            self._call_timer.cancel()
            self._call_timer = None
        self._set_call_status(call, status, reason)
        # Requests still waiting on this call's CID will never be answered.
        error = _call_ended_error(call)
        for waiter in self._waiters:
            if waiter.cid == call.cid and not waiter.future.done():
                waiter.future.set_exception(error)


class _MonitorContext:
    """Async context manager returned by :meth:`AiphoneJoClient.monitor`."""

    def __init__(self, client: AiphoneJoClient, term_id: int, term_kind: int) -> None:
        self._client = client
        self._term_id = term_id
        self._term_kind = term_kind
        self._session: MonitorSession | None = None

    async def __aenter__(self) -> MonitorSession:
        self._session = await self._client._open_monitor(self._term_id, self._term_kind)
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._session is not None:
            await self._session.close()
