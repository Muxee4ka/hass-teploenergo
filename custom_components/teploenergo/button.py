from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import TeploenergoCoordinator
from .entity import TeploenergoEntity
from .exceptions import TeploenergoConnectionError
from .services import SERVICE_GET_BILL

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TeploenergoCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            TeploenergoSendReadingsButton(coordinator),
            TeploenergoDownloadBillButton(coordinator),
        ]
    )


class TeploenergoSendReadingsButton(TeploenergoEntity, ButtonEntity):
    _attr_icon = "mdi:arrow-top-right"

    def __init__(self, coordinator: TeploenergoCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.ls}_send_readings"
        self._attr_name = "Передача показаний"

    async def async_press(self) -> None:
        coordinator = self.coordinator
        sent = 0
        for meter_id, entity in coordinator.meter_inputs.items():
            if entity.native_value is None:
                continue
            try:
                await coordinator.api.send_meter_reading(
                    ls=coordinator.ls,
                    meter_id=meter_id,
                    value=entity.native_value,
                )
                sent += 1
            except TeploenergoConnectionError as exc:
                _LOGGER.error("Failed to send reading for meter %s: %s", meter_id, exc)

        if sent:
            await coordinator.async_request_refresh()


class TeploenergoDownloadBillButton(TeploenergoEntity, ButtonEntity):
    _attr_translation_key = "download_bill"
    _attr_icon = "mdi:receipt-text-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: TeploenergoCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.ls}_download_bill"

    async def async_press(self) -> None:
        if not self.registry_entry or not (device_id := self.registry_entry.device_id):
            _LOGGER.error("Cannot download bill: device_id not found in entity registry")
            return

        await self.hass.services.async_call(
            DOMAIN,
            SERVICE_GET_BILL,
            {ATTR_DEVICE_ID: device_id},
            blocking=True,
        )
