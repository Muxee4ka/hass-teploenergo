"""Teploenergo NN services."""

from __future__ import annotations

import inspect
import logging
import pathlib
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.const import ATTR_DATE, ATTR_DEVICE_ID, CONF_ERROR, CONF_URL
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import verify_domain_control

from .const import DOMAIN
from .coordinator import TeploenergoCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_GET_BILL = "get_bill"

SERVICE_BASE_SCHEMA = {vol.Required(ATTR_DEVICE_ID): cv.string}
SERVICE_GET_BILL_SCHEMA = vol.Schema({**SERVICE_BASE_SCHEMA})


@dataclass
class ServiceDescription:
    """Describe a Teploenergo NN service."""

    name: str
    service_func: Callable[
        [HomeAssistant, ServiceCall, TeploenergoCoordinator], Awaitable[dict[str, Any]]
    ]
    schema: vol.Schema | None = None


def get_previous_month() -> date:
    """Return the first day of the previous month."""
    today = date.today()
    return (today - timedelta(days=today.day)).replace(day=1)


async def async_get_coordinator(
    hass: HomeAssistant, device_id: str | None
) -> TeploenergoCoordinator:
    """Resolve TeploenergoCoordinator for a Home Assistant device ID."""
    if device_id is None:
        raise ValueError("Device is undefined")

    device_entry = dr.async_get(hass).async_get(device_id)
    if device_entry is None:
        raise ValueError(f"Device {device_id} not found")

    for entry_id in device_entry.config_entries:
        config_entry = hass.config_entries.async_get_entry(entry_id)
        if config_entry is not None and config_entry.domain == DOMAIN:
            return hass.data[DOMAIN][entry_id]

    raise ValueError(f"Config entry for {device_id} not found")


async def _async_handle_get_bill(
    hass: HomeAssistant,
    service_call: ServiceCall,
    coordinator: TeploenergoCoordinator,
) -> dict[str, Any]:
    """Download bill PDF to temp directory and return metadata for event."""
    bill_date = get_previous_month().isoformat()
    pdf_bytes = await coordinator.async_get_bill()
    if not pdf_bytes:
        raise HomeAssistantError(f"{service_call.service}: Empty response from API.")

    save_path = pathlib.Path(tempfile.gettempdir()) / f"bill_{coordinator.ls}.pdf"
    await hass.async_add_executor_job(save_path.write_bytes, pdf_bytes)

    return {
        ATTR_DATE: bill_date,
        CONF_URL: str(save_path),
    }


SERVICES: dict[str, ServiceDescription] = {
    SERVICE_GET_BILL: ServiceDescription(
        SERVICE_GET_BILL,
        _async_handle_get_bill,
        SERVICE_GET_BILL_SCHEMA,
    ),
}


def _verify_domain_control(hass: HomeAssistant, domain: str):
    """Support both HA >=2025 verify_domain_control(domain) and older (hass, domain)."""
    if len(inspect.signature(verify_domain_control).parameters) == 1:
        return verify_domain_control(domain)  # type: ignore[call-arg]
    return verify_domain_control(hass, domain)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register Teploenergo NN services."""

    @_verify_domain_control(hass, DOMAIN)
    async def _async_handle_service(service_call: ServiceCall) -> None:
        _LOGGER.debug("Service call %s", service_call.service)
        device_id = service_call.data.get(ATTR_DEVICE_ID)

        try:
            coordinator = await async_get_coordinator(hass, device_id)
            result = await SERVICES[service_call.service].service_func(
                hass, service_call, coordinator
            )
            hass.bus.async_fire(
                event_type=f"{DOMAIN}_{service_call.service}_completed",
                event_data={ATTR_DEVICE_ID: device_id, **result},
                context=service_call.context,
            )
            _LOGGER.debug("Service call '%s' successfully finished", service_call.service)
        except Exception as exc:
            _LOGGER.error("Service call '%s' failed. Error: %s", service_call.service, exc)
            hass.bus.async_fire(
                event_type=f"{DOMAIN}_{service_call.service}_failed",
                event_data={
                    ATTR_DEVICE_ID: device_id,
                    CONF_ERROR: str(exc),
                },
                context=service_call.context,
            )
            raise HomeAssistantError(
                f"Service call {service_call.service} failed. Error: {exc}"
            ) from exc

    for service in SERVICES.values():
        if hass.services.has_service(DOMAIN, service.name):
            continue
        hass.services.async_register(
            DOMAIN,
            service.name,
            _async_handle_service,
            service.schema,
        )


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unregister Teploenergo NN services when no config entries remain."""
    if hass.data.get(DOMAIN):
        return

    for service in SERVICES:
        hass.services.async_remove(domain=DOMAIN, service=service)
