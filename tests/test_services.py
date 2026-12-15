"""Tests for Teploenergo services and download bill button."""

from __future__ import annotations

import pathlib
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import ATTR_DATE, ATTR_DEVICE_ID, CONF_ERROR, CONF_URL
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.teploenergo.const import DOMAIN
from custom_components.teploenergo.exceptions import TeploenergoConnectionError
from custom_components.teploenergo.services import SERVICE_GET_BILL

from .conftest import MOCK_ACCOUNT, MOCK_ACCRUALS, MOCK_METERS, TEST_LS


def _make_api_mock(pdf_bytes: bytes = b"%PDF-1.7 test bill", download_exc: Exception | None = None):
    api = AsyncMock()
    api.is_authenticated = True
    api.authenticate = AsyncMock()
    api.get_accounts = AsyncMock(return_value=[MOCK_ACCOUNT])
    api.get_debt = AsyncMock(return_value=0.0)
    api.get_accruals = AsyncMock(return_value=MOCK_ACCRUALS)
    api.get_meters = AsyncMock(return_value=MOCK_METERS)
    api.download_bill = AsyncMock(return_value=pdf_bytes, side_effect=download_exc)
    api.close = AsyncMock()
    return api


async def _setup_entry(hass, mock_config_entry, api_mock):
    mock_config_entry.add_to_hass(hass)
    with patch("custom_components.teploenergo.TeploenergoApi", return_value=api_mock):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()


async def test_download_bill_button_calls_service_and_fires_event(hass, mock_config_entry):
    api_mock = _make_api_mock(pdf_bytes=b"%PDF-1.7 button pdf")
    await _setup_entry(hass, mock_config_entry, api_mock)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_{SERVICE_GET_BILL}_completed", events.append)

    entity_reg = er.async_get(hass)
    button_entity_id = entity_reg.async_get_entity_id(
        "button", DOMAIN, f"{DOMAIN}_{TEST_LS}_download_bill"
    )
    assert button_entity_id is not None

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": button_entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    api_mock.download_bill.assert_awaited_once_with(TEST_LS)
    assert len(events) == 1
    data = events[0].data

    device_entry = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, TEST_LS)})
    assert device_entry is not None
    assert data[ATTR_DEVICE_ID] == device_entry.id
    assert date.fromisoformat(data[ATTR_DATE])

    saved_path = pathlib.Path(data[CONF_URL])
    try:
        assert saved_path.name == f"bill_{TEST_LS}.pdf"
        assert saved_path.read_bytes() == b"%PDF-1.7 button pdf"
    finally:
        saved_path.unlink(missing_ok=True)


async def test_get_bill_service_failure_fires_failed_event(hass, mock_config_entry):
    api_mock = _make_api_mock(download_exc=TeploenergoConnectionError("HTTP 500"))
    await _setup_entry(hass, mock_config_entry, api_mock)

    failed_events = []
    hass.bus.async_listen(f"{DOMAIN}_{SERVICE_GET_BILL}_failed", failed_events.append)

    device_entry = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, TEST_LS)})
    assert device_entry is not None

    with pytest.raises(HomeAssistantError, match="HTTP 500"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_BILL,
            {ATTR_DEVICE_ID: device_entry.id},
            blocking=True,
        )
    await hass.async_block_till_done()

    assert len(failed_events) == 1
    assert failed_events[0].data[ATTR_DEVICE_ID] == device_entry.id
    assert "HTTP 500" in failed_events[0].data[CONF_ERROR]


async def test_unload_entry_removes_service(hass, mock_config_entry):
    api_mock = _make_api_mock()
    await _setup_entry(hass, mock_config_entry, api_mock)

    assert hass.services.has_service(DOMAIN, SERVICE_GET_BILL)

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert not hass.services.has_service(DOMAIN, SERVICE_GET_BILL)
