"""Tests for the pairing config flow."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aiphone_jo.api import loggable_server
from custom_components.aiphone_jo.const import (
    CONF_CALL_ANSWERING,
    CONF_CALL_TALK,
    CONF_CREDENTIALS,
    CONF_FINGERPRINT,
    CONF_GO2RTC_PASSWORD,
    CONF_GO2RTC_URL,
    CONF_GO2RTC_USERNAME,
    CONF_IMAGE_REFRESH,
    CONF_MONITOR,
    CONF_PACKET_PROBE,
    CONF_REGION,
    CONF_RING_SNAPSHOT,
    CONF_STATION,
    CONF_STATIONS,
    DOMAIN,
)
from custom_components.aiphone_jo.vendor.aiphone_jo import (
    CloudApiError,
    CloudCredentials,
    DiscoveredMonitor,
    DiscoveryError,
    IncompatibleVersionError,
    PairingCloudError,
    PairingError,
    PairingFailureReason,
    PairingFlow,
    PairingTimeoutError,
    PeerCertificate,
    ProtocolError,
    UntrustedPeerError,
)

from .conftest import (
    FINGERPRINT_ID,
    MONITOR,
    OTHER_FINGERPRINT,
    OTHER_MONITOR,
    VALID_CODE,
    FakePairing,
    entry_data,
    link_closed,
    make_credentials,
    peer,
    rejected,
)
from .fake_go2rtc import FakeGo2Rtc


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return result


async def _configure(
    hass: HomeAssistant,
    result: dict[str, Any],
    user_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input or {}
    )


async def _to_code(hass: HomeAssistant) -> dict[str, Any]:
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert result["step_id"] == "confirm_fingerprint"
    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "code"
    return result


async def _to_name(hass: HomeAssistant) -> dict[str, Any]:
    result = await _configure(hass, await _to_code(hass), {"code": VALID_CODE})
    assert result["step_id"] == "terminal_name"
    return result


async def _finish(hass: HomeAssistant, result: dict[str, Any]) -> dict[str, Any]:
    """From the resume step: reconnect, enter the code and the name."""
    result = await _configure(hass, result)
    assert result["step_id"] == "code"
    result = await _configure(hass, result, {"code": VALID_CODE})
    return await _configure(hass, result, {"terminal_name": "Hall"})


def _error(result: dict[str, Any]) -> str:
    assert result["type"] is FlowResultType.FORM
    return result["errors"]["base"]


async def test_full_pairing(
    hass: HomeAssistant, pairing: FakePairing, credentials: CloudCredentials
) -> None:
    """Discovery, trust, code and name create the entry."""
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert result["step_id"] == "confirm_fingerprint"
    assert result["description_placeholders"]["fingerprint"] == ":".join(["AB"] * 32)
    assert "request_code" not in pairing.calls

    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "code"
    assert pairing.calls.count("request_code") == 1

    result = await _configure(hass, result, {"code": f" {VALID_CODE} "})
    result = await _configure(hass, result, {"terminal_name": "Hall"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == credentials.monitor_id
    assert entry.unique_id.startswith("jo-")
    assert entry.minor_version == 2
    assert entry.data[CONF_MONITOR][CONF_FINGERPRINT] == FINGERPRINT_ID
    stored = entry.data[CONF_CREDENTIALS]
    assert stored["term_name"] == "Hall"
    assert stored["schema"] == 1
    assert "cert_pem" in stored
    assert [s["id"] for s in entry.data[CONF_STATIONS]] == [101, 102]
    assert pairing.auto_rename == [False]
    assert pairing.closed
    assert "cancel" not in pairing.calls


@pytest.mark.parametrize(
    ("user_input", "region", "origin"),
    [
        ({}, "us", "api-r1.jo.aiphone-app.net"),
        ({"region": "oceania"}, "oceania", "api-r4.jo.aiphone-app.net"),
    ],
)
async def test_region(
    hass: HomeAssistant,
    pairing: FakePairing,
    user_input: dict[str, str],
    region: str,
    origin: str,
) -> None:
    """The region selects the Aiphone server and is stored."""
    result = await _configure(
        hass, await _start(hass), {"method": "discover", **user_input}
    )
    result = await _configure(hass, result, {"trust": True})
    result = await _configure(hass, result, {"code": VALID_CODE})
    result = await _configure(hass, result, {"terminal_name": "Hall"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_REGION] == region
    assert pairing.api_origins == [origin]


async def test_cloud_failure_logs_server(
    hass: HomeAssistant, pairing: FakePairing, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused registration names the server and the HTTP status."""
    pairing.fail(
        "register_cloud",
        PairingCloudError(
            "/registClient answered HTTP 403.",
            status=403,
            reason=PairingFailureReason.CLOUD_HTTP_ERROR,
            mid="71001",
            rslt=403,
        ),
    )
    result = await _configure(
        hass, await _start(hass), {"method": "discover", "region": "oceania"}
    )
    result = await _configure(hass, result, {"trust": True})
    result = await _configure(hass, result, {"code": VALID_CODE})
    await _configure(hass, result, {"terminal_name": "Hall"})
    [record] = [r for r in caplog.records if "Pairing failed" in r.message]
    assert record.levelname == "WARNING"
    assert "region oceania, server api-r4.jo.aiphone-app.net" in record.message
    assert "HTTP 403" in record.message


def test_loggable_server() -> None:
    """Only regional names are logged; endpoints are masked."""
    assert loggable_server("api-r4.jo.aiphone-app.net") == "api-r4.jo.aiphone-app.net"
    assert (
        loggable_server("example-ats.iot.example-1.amazonaws.com")
        == "[masked].iot.example-1.amazonaws.com"
    )
    assert "example" not in loggable_server("example.aiphone-app.net")


async def test_region_changed_after_error(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """Another region chosen after a failed connection is taken into account."""
    pairing.fail("connect", link_closed())
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert _error(result) == "cannot_connect"
    result = await _configure(hass, result, {"method": "discover", "region": "oceania"})
    assert result["step_id"] == "confirm_fingerprint"
    assert pairing.api_origins == [
        "api-r1.jo.aiphone-app.net",
        "api-r4.jo.aiphone-app.net",
    ]


async def test_region_kept_when_pairing_again(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """Pairing again proposes the region of the entry."""
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_REGION: "oceania"}
    )
    result = await config_entry.start_reauth_flow(hass)
    result = await _configure(hass, result)
    assert result["data_schema"]({})["region"] == "oceania"
    await _configure(hass, result, {"method": "discover"})
    assert pairing.api_origins == ["api-r4.jo.aiphone-app.net"]


async def test_room_info_failure_is_not_blocking(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """The entry is created even if the stations cannot be listed yet."""
    pairing.room_info.side_effect = CloudApiError("down")  # type: ignore[attr-defined]
    result = await _configure(hass, await _to_name(hass), {"terminal_name": "Hall"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_STATIONS] == []


async def test_several_monitors(hass: HomeAssistant, pairing: FakePairing) -> None:
    """The user picks a monitor when several answer."""
    pairing.discover.return_value = [MONITOR, OTHER_MONITOR]  # type: ignore[attr-defined]
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert result["step_id"] == "pick_monitor"
    result = await _configure(hass, result, {"monitor": "192.0.2.11:50000"})
    assert result["step_id"] == "confirm_fingerprint"
    assert result["description_placeholders"]["address"] == "192.0.2.11"


async def test_no_monitor_found(hass: HomeAssistant, pairing: FakePairing) -> None:
    """An actionable error is shown when nobody answers."""
    pairing.discover.return_value = []  # type: ignore[attr-defined]
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert _error(result) == "no_monitor_found"
    assert result["step_id"] == "user"


@pytest.mark.parametrize(
    ("rslt", "key"),
    [(1, "retry"), (2, "registration_in_progress"), (3, "smartphone_limit")],
)
async def test_discovery_refused(
    hass: HomeAssistant, pairing: FakePairing, rslt: int, key: str
) -> None:
    """Refusals reported by the monitor during discovery are explained."""
    refused = DiscoveredMonitor(address="192.0.2.10", port=0, system=4, rslt=rslt)
    pairing.discover.return_value = [refused]  # type: ignore[attr-defined]
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert _error(result) == key
    assert "connect" not in pairing.calls


async def test_discovery_failure(hass: HomeAssistant, pairing: FakePairing) -> None:
    """Socket errors show the raw reason."""
    pairing.discover.side_effect = DiscoveryError("port in use")  # type: ignore[attr-defined]
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert _error(result) == "discovery_failed"
    assert result["description_placeholders"]["code"] == "port in use"


async def test_manual_address(hass: HomeAssistant, pairing: FakePairing) -> None:
    """Manual address: unicast discovery, then fallback on the given port."""
    discover: AsyncMock = pairing.discover  # type: ignore[attr-defined]
    discover.return_value = []
    result = await _configure(hass, await _start(hass), {"method": "manual"})
    assert result["step_id"] == "manual"

    result = await _configure(hass, result, {"host": "192.0.2.10"})
    assert _error(result) == "no_monitor_at_address"
    assert discover.call_args.args[1] == "192.0.2.10"

    result = await _configure(hass, result, {"host": "192.0.2.10", "port": 50000})
    assert result["step_id"] == "confirm_fingerprint"


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (
            PairingError("TLS", reason=PairingFailureReason.TLS_FAILED),
            "cannot_connect",
        ),
        (link_closed(), "cannot_connect"),
        (
            IncompatibleVersionError("SYS 3", mid="70002", rslt=1),
            "incompatible_version",
        ),
    ],
)
async def test_connection_failure(
    hass: HomeAssistant, pairing: FakePairing, error: Exception, key: str
) -> None:
    """Connection failures send the user back with an explanation."""
    pairing.fail("connect", error)
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert result["step_id"] == "user"
    assert _error(result) == key


async def test_fingerprint_refused(hass: HomeAssistant, pairing: FakePairing) -> None:
    """Refusing the certificate aborts without sending anything."""
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    result = await _configure(hass, result, {"trust": False})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "fingerprint_rejected"
    assert "request_code" not in pairing.calls
    assert pairing.closed


async def test_already_configured_by_fingerprint(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """A known certificate aborts before anything is sent."""
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert "approve" not in pairing.calls
    assert pairing.closed


async def test_already_configured_by_monitor_id(
    hass: HomeAssistant,
    pairing: FakePairing,
    config_entry: MockConfigEntry,
) -> None:
    """A known monitor with a new certificate aborts and drops the registration."""
    pairing.peer = peer(OTHER_FINGERPRINT)
    result = await _to_name(hass)
    result = await _configure(hass, result, {"terminal_name": "Hall"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert "cancel" in pairing.calls
    assert "register_terminal" not in pairing.calls


async def test_wrong_code_same_connection(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """A wrong code (RSLT 2) is corrected on the same connection."""
    result = await _configure(hass, await _to_code(hass), {"code": "0000"})
    assert _error(result) == "invalid_code"
    result = await _configure(hass, result, {"code": VALID_CODE})
    assert result["step_id"] == "terminal_name"
    assert "reconnect" not in pairing.calls


@pytest.mark.parametrize(
    ("rslt", "key"), [(1, "invalid_code_new_code"), (3, "code_expired")]
)
async def test_code_error_requests_new_code(
    hass: HomeAssistant, pairing: FakePairing, rslt: int, key: str
) -> None:
    """When the monitor closes the link, a new code is requested automatically."""
    pairing.fail("authenticate", rejected("11003", rslt))
    result = await _configure(hass, await _to_code(hass), {"code": VALID_CODE})
    assert _error(result) == key
    assert pairing.calls.count("reconnect") == 1
    assert pairing.calls.count("request_code") == 2
    result = await _configure(hass, result, {"code": VALID_CODE})
    assert result["step_id"] == "terminal_name"


async def test_code_error_reconnect_fails(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """If the automatic new code fails, the user can resume later."""
    pairing.fail("authenticate", rejected("11003", 3))
    pairing.fail("reconnect", link_closed())
    result = await _configure(hass, await _to_code(hass), {"code": VALID_CODE})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == "code_expired"
    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_code_request_refused(hass: HomeAssistant, pairing: FakePairing) -> None:
    """11002 refusals are explained on the resume step."""
    pairing.fail("request_code", rejected("11002", 4))
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == "eula_not_accepted"


async def test_name_validation_and_taken(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """Names are checked locally, and a taken name can be changed in place."""
    pairing.taken_names.add("HomeAssist")
    result = await _to_name(hass)
    result = await _configure(hass, result, {"terminal_name": "A" * 13})
    assert _error(result) == "name_too_long"
    result = await _configure(hass, result, {"terminal_name": "HomeAssist"})
    assert _error(result) == "name_taken"
    result = await _configure(hass, result, {"terminal_name": "Hall"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pairing.calls.count("register_cloud") == 1
    assert "reconnect" not in pairing.calls


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (rejected("11005", 1), "retry"),
        (rejected("11005", 4), "eula_not_accepted"),
        (rejected("11005", 9), "monitor_rejected"),
        (ProtocolError("bad frame"), "unknown"),
    ],
)
async def test_registration_errors_resume(
    hass: HomeAssistant, pairing: FakePairing, error: Exception, key: str
) -> None:
    """Errors that close the link are explained, then pairing resumes."""
    pairing.fail("register_terminal", error)
    result = await _configure(hass, await _to_name(hass), {"terminal_name": "Hall"})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == key
    assert result["description_placeholders"]["code"]
    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pairing.calls.count("reconnect") == 1


def _cloud_error(
    status: int | None, kind: str, reason: PairingFailureReason, retry: bool
) -> PairingCloudError:
    return PairingCloudError(
        "cloud",
        status=status,
        kind=kind,
        reason=reason,
        mid="71001" if status else None,
        rslt=status,
        retry_same_connection=retry,
    )


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (
            _cloud_error(
                None, "network", PairingFailureReason.CLOUD_NETWORK_ERROR, True
            ),
            "cloud_unreachable",
        ),
        (
            _cloud_error(503, "http", PairingFailureReason.CLOUD_HTTP_ERROR, True),
            "cloud_error",
        ),
    ],
)
async def test_cloud_errors_same_connection(
    hass: HomeAssistant, pairing: FakePairing, error: Exception, key: str
) -> None:
    """Transient /registClient failures are retried without pairing again."""
    pairing.fail("register_cloud", error)
    result = await _configure(hass, await _to_name(hass), {"terminal_name": "Hall"})
    assert result["step_id"] == "terminal_name"
    assert _error(result) == key
    result = await _configure(hass, result, {"terminal_name": "Hall"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "reconnect" not in pairing.calls


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (
            _cloud_error(451, "http", PairingFailureReason.EULA_NOT_ACCEPTED, False),
            "eula_not_accepted",
        ),
        (
            _cloud_error(400, "http", PairingFailureReason.CLOUD_HTTP_ERROR, False),
            "cloud_error",
        ),
        (
            _cloud_error(
                None,
                "invalid_response",
                PairingFailureReason.CLOUD_INVALID_RESPONSE,
                False,
            ),
            "cloud_invalid_response",
        ),
    ],
)
async def test_cloud_errors_resume(
    hass: HomeAssistant, pairing: FakePairing, error: Exception, key: str
) -> None:
    """Definitive /registClient failures resume from a new connection."""
    pairing.fail("register_cloud", error)
    result = await _configure(hass, await _to_name(hass), {"terminal_name": "Hall"})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == key
    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_cloud_timeout(hass: HomeAssistant, pairing: FakePairing) -> None:
    """A cloud timeout has its own message."""
    error = _cloud_error(
        None, "network", PairingFailureReason.CLOUD_NETWORK_ERROR, True
    )
    cause = CloudApiError("timeout", kind="network")
    cause.__cause__ = TimeoutError()
    error.__cause__ = cause
    pairing.fail("register_cloud", error)
    result = await _configure(hass, await _to_name(hass), {"terminal_name": "Hall"})
    assert _error(result) == "cloud_timeout"


async def test_window_closed_then_resume(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """A closed pairing window can be resumed without starting over."""
    pairing.fail("authenticate", link_closed())
    result = await _configure(hass, await _to_code(hass), {"code": VALID_CODE})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == "link_closed"

    pairing.fail(
        "reconnect", PairingError("TLS", reason=PairingFailureReason.TLS_FAILED)
    )
    result = await _configure(hass, result)
    assert _error(result) == "cannot_connect"

    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pairing.calls.count("approve") == 1


async def test_window_closed_while_checking_fingerprint(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """The link closes while the fingerprint is displayed: resume, no error."""
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    assert result["step_id"] == "confirm_fingerprint"
    pairing.connected = False

    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == "link_closed"

    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_MONITOR][CONF_FINGERPRINT] == FINGERPRINT_ID
    assert pairing.calls.count("connect") == 2
    assert "reconnect" not in pairing.calls


async def test_window_closed_while_checking_fingerprint_then_changed(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """A different certificate on the new connection must be approved again."""
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    pairing.connected = False
    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "pairing_window_closed"

    pairing.peer = peer(OTHER_FINGERPRINT)
    result = await _configure(hass, result)
    assert result["step_id"] == "fingerprint_changed"
    assert result["description_placeholders"]["previous"] == ":".join(["AB"] * 32)
    assert result["description_placeholders"]["fingerprint"] == OTHER_FINGERPRINT

    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "code"
    result = await _configure(hass, result, {"code": VALID_CODE})
    result = await _configure(hass, result, {"terminal_name": "Hall"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_MONITOR][CONF_FINGERPRINT] == "cd" * 32


class _ClosingLink:
    """Local link of a monitor that can close the connection at any time."""

    def __init__(self) -> None:
        self.on_disconnect: Callable[[], None] | None = None
        self.connected = False

    async def connect(
        self,
        host: str,
        port: int,
        *,
        decide: Callable[[PeerCertificate], bool],
        **kwargs: Any,
    ) -> PeerCertificate:
        certificate = peer()
        if not decide(certificate):
            raise UntrustedPeerError("untrusted", peer=certificate)
        self.connected = True
        return certificate

    async def request(
        self, mid: str, payload: Any, response_mid: str, **kwargs: Any
    ) -> dict[str, Any]:
        return {"HEADER": {"MID": response_mid}, "BODY": {"RSLT": 0, "OTPASS": "x"}}

    async def close(self) -> None:
        self.connected = False


async def test_window_closed_while_checking_fingerprint_library(
    hass: HomeAssistant,
) -> None:
    """Same case with the library pairing flow: no unexpected error."""
    link = _ClosingLink()
    with (
        patch(
            "custom_components.aiphone_jo.config_flow.PairingFlow",
            side_effect=lambda session, **kwargs: PairingFlow(
                session, link=link, **kwargs
            ),
        ),
        patch(
            "custom_components.aiphone_jo.config_flow.async_discover",
            AsyncMock(return_value=[MONITOR]),
        ),
    ):
        result = await _configure(hass, await _start(hass), {"method": "discover"})
        assert result["step_id"] == "confirm_fingerprint"
        link.connected = False

        result = await _configure(hass, result, {"trust": True})
        assert result["step_id"] == "pairing_window_closed"
        assert _error(result) == "link_closed"
        assert "PairingLinkClosedError" in result["description_placeholders"]["code"]

        result = await _configure(hass, result)
        assert result["step_id"] == "code"
        assert link.connected


async def test_timeout(hass: HomeAssistant, pairing: FakePairing) -> None:
    """A monitor timeout leads to the resume step with an explanation."""
    pairing.fail("request_code", PairingTimeoutError("late", mid="11002"))
    result = await _configure(hass, await _start(hass), {"method": "discover"})
    result = await _configure(hass, result, {"trust": True})
    assert result["step_id"] == "pairing_window_closed"
    assert _error(result) == "timeout"


async def test_dismissed_flow_cancels(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """Closing the dialog drops the link and any unfinished registration."""
    result = await _to_name(hass)
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert "cancel" in pairing.calls
    assert pairing.closed


async def test_reauth(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """Re-pairing the same monitor replaces the credentials silently."""
    unique_id = config_entry.unique_id
    with (
        patch("custom_components.aiphone_jo.async_setup_entry", return_value=True),
        patch(
            "custom_components.aiphone_jo.config_flow.async_unregister",
            return_value=False,
        ) as unregister,
        patch(
            "custom_components.aiphone_jo.config_flow.async_notify_manual_removal"
        ) as notify,
    ):
        result = await config_entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
        result = await _configure(hass, result)
        assert result["step_id"] == "user"
        result = await _configure(hass, result, {"method": "discover"})
        assert result["step_id"] == "code"
        assert "approve" not in pairing.calls
        result = await _configure(hass, result, {"code": VALID_CODE})
        assert result["data_schema"]({})["terminal_name"] == "HomeAssist"
        result = await _configure(hass, result, {"terminal_name": "HomeAssist"})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.unique_id == unique_id
    unregister.assert_awaited_once()
    notify.assert_not_called()


async def test_reauth_fingerprint_changed(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """A new certificate needs an explicit opt-in; the monitor id is kept."""
    unique_id = config_entry.unique_id
    pairing.peer = peer(OTHER_FINGERPRINT)
    with patch("custom_components.aiphone_jo.async_setup_entry", return_value=True):
        result = await config_entry.start_reauth_flow(hass)
        result = await _configure(hass, result)
        result = await _configure(hass, result, {"method": "discover"})
        assert result["step_id"] == "fingerprint_changed"
        assert result["description_placeholders"]["previous"] == ":".join(["AB"] * 32)
        result = await _configure(hass, result, {"trust": True})
        assert result["step_id"] == "code"
        result = await _configure(hass, result, {"code": VALID_CODE})
        result = await _configure(hass, result, {"terminal_name": "HomeAssist"})
        await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert config_entry.unique_id == unique_id
    assert config_entry.data[CONF_MONITOR][CONF_FINGERPRINT] == "cd" * 32


async def test_reauth_fingerprint_changed_refused(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """Refusing the new certificate aborts."""
    pairing.peer = peer(OTHER_FINGERPRINT)
    result = await config_entry.start_reauth_flow(hass)
    result = await _configure(hass, result)
    result = await _configure(hass, result, {"method": "discover"})
    result = await _configure(hass, result, {"trust": False})
    assert result["reason"] == "fingerprint_rejected"


async def test_reauth_wrong_monitor(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """Re-pairing another monitor is refused and its registration dropped."""
    pairing.credentials = make_credentials(monitor="other-monitor")
    result = await config_entry.start_reauth_flow(hass)
    result = await _configure(hass, result)
    result = await _configure(hass, result, {"method": "discover"})
    result = await _configure(hass, result, {"code": VALID_CODE})
    result = await _configure(hass, result, {"terminal_name": "HomeAssist"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_monitor"
    assert "cancel" in pairing.calls


async def test_reconfigure(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """Reconfigure pairs again and unregisters the previous terminal."""
    with (
        patch("custom_components.aiphone_jo.async_setup_entry", return_value=True),
        patch(
            "custom_components.aiphone_jo.config_flow.async_unregister",
            return_value=True,
        ) as unregister,
        patch(
            "custom_components.aiphone_jo.config_flow.async_notify_manual_removal"
        ) as notify,
    ):
        result = await config_entry.start_reconfigure_flow(hass)
        assert result["step_id"] == "reconfigure"
        result = await _configure(hass, result, {"terminal_name": "A" * 13})
        assert _error(result) == "name_too_long"
        result = await _configure(hass, result, {"terminal_name": "Hall"})
        result = await _configure(hass, result, {"method": "discover"})
        result = await _configure(hass, result, {"code": VALID_CODE})
        assert result["data_schema"]({})["terminal_name"] == "Hall"
        result = await _configure(hass, result, {"terminal_name": "Hall"})
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_CREDENTIALS]["term_name"] == "Hall"
    previous = unregister.await_args.args[1]
    assert previous.term_name == "HomeAssist"
    notify.assert_not_called()


async def test_reconfigure_unregister_failure_notifies(
    hass: HomeAssistant, pairing: FakePairing, config_entry: MockConfigEntry
) -> None:
    """If the previous terminal cannot be unregistered, the user is told."""
    with (
        patch("custom_components.aiphone_jo.async_setup_entry", return_value=True),
        patch(
            "custom_components.aiphone_jo.config_flow.async_unregister",
            return_value=False,
        ),
        patch(
            "custom_components.aiphone_jo.config_flow.async_notify_manual_removal"
        ) as notify,
    ):
        result = await config_entry.start_reconfigure_flow(hass)
        result = await _configure(hass, result, {"terminal_name": "Hall"})
        result = await _configure(hass, result, {"method": "discover"})
        result = await _configure(hass, result, {"code": VALID_CODE})
        result = await _configure(hass, result, {"terminal_name": "Hall"})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    notify.assert_awaited_once()


async def test_options(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    """The station carrying the output session can be chosen."""
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["step_id"] == "init"
    defaults = result["data_schema"]({})
    assert defaults == {
        CONF_STATION: "101",
        CONF_IMAGE_REFRESH: 30,
        CONF_CALL_ANSWERING: False,
        CONF_CALL_TALK: False,
        CONF_RING_SNAPSHOT: False,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_STATION: "102", CONF_IMAGE_REFRESH: 120}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {
        CONF_STATION: 102,
        CONF_IMAGE_REFRESH: 120,
        CONF_CALL_ANSWERING: False,
        CONF_CALL_TALK: False,
        CONF_RING_SNAPSHOT: False,
    }


@pytest.mark.parametrize(
    ("language", "labels"),
    [("en", ["Entrance 1", "Garden"]), ("fr", ["Entrée 1", "Garden"])],
)
async def test_options_default_station_names(
    hass: HomeAssistant,
    credentials: CloudCredentials,
    language: str,
    labels: list[str],
) -> None:
    """Factory default station names are translated, custom names kept."""
    hass.config.language = language
    stations = [
        {"id": 101, "kind": 5, "name": "玄関1", "camera": True},
        {"id": 102, "kind": 5, "name": "Garden", "camera": True},
    ]
    entry = MockConfigEntry(
        domain=DOMAIN, data={**entry_data(credentials), CONF_STATIONS: stations}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    selector = result["data_schema"].schema[CONF_STATION]
    assert [o["label"] for o in selector.config["options"]] == labels
    assert [o["value"] for o in selector.config["options"]] == ["101", "102"]


@pytest.mark.parametrize("value", [9, 3601])
async def test_options_refresh_bounds(
    hass: HomeAssistant, config_entry: MockConfigEntry, value: int
) -> None:
    """The image refresh interval is bounded."""
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_STATION: "101", CONF_IMAGE_REFRESH: value}
        )


async def test_options_without_stations(
    hass: HomeAssistant, credentials: CloudCredentials
) -> None:
    """Without known stations, only the refresh interval is offered."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={**entry_data(credentials), CONF_STATIONS: []}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["data_schema"]({}) == {
        CONF_IMAGE_REFRESH: 30,
        CONF_CALL_ANSWERING: False,
        CONF_CALL_TALK: False,
        CONF_RING_SNAPSHOT: False,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_IMAGE_REFRESH: 60}
    )
    assert entry.options == {
        CONF_IMAGE_REFRESH: 60,
        CONF_CALL_ANSWERING: False,
        CONF_CALL_TALK: False,
        CONF_RING_SNAPSHOT: False,
    }


async def test_options_packet_probe(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The packet probe is off, and only kept in the options while enabled."""
    base = {CONF_STATION: "101", CONF_IMAGE_REFRESH: 30}
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert CONF_PACKET_PROBE not in result["data_schema"]({})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_PACKET_PROBE: True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_PACKET_PROBE] is True
    # Shown enabled the next time; turned off, it leaves the options.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["data_schema"]({})[CONF_PACKET_PROBE] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_PACKET_PROBE: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_PACKET_PROBE not in config_entry.options


async def test_options_go2rtc_url(
    hass: HomeAssistant, config_entry: MockConfigEntry, go2rtc: FakeGo2Rtc
) -> None:
    """A go2rtc URL is checked before being saved."""
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    base = {CONF_STATION: "101", CONF_IMAGE_REFRESH: 30}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_GO2RTC_URL: "192.0.2.10:1984"}
    )
    assert result["errors"] == {CONF_GO2RTC_URL: "invalid_url"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_GO2RTC_URL: "http://127.0.0.1:9"}
    )
    assert result["errors"] == {"base": "go2rtc_cannot_connect"}
    url = hass.data["go2rtc"].url
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **base,
            CONF_GO2RTC_URL: url,
            CONF_GO2RTC_USERNAME: "user",
            CONF_GO2RTC_PASSWORD: "example-password",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {
        CONF_STATION: 101,
        CONF_IMAGE_REFRESH: 30,
        CONF_CALL_ANSWERING: False,
        CONF_CALL_TALK: False,
        CONF_RING_SNAPSHOT: False,
        CONF_GO2RTC_URL: url,
        CONF_GO2RTC_USERNAME: "user",
        CONF_GO2RTC_PASSWORD: "example-password",
    }
