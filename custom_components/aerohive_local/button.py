"""Buttons for Aerohive Local: reboot and PoE power cycle."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .commands import DIALECT_WING
from .coordinator import AerohiveConfigEntry, AerohiveCoordinator, AerohiveData
from .entity import AerohiveEntity, async_add_dynamic_entities, port_label
from .overview import async_setup_platform_entities, is_overview

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: AerohiveConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    if is_overview(entry):
        await async_setup_platform_entities("button", hass, entry, async_add_entities)
        return
    coordinator = entry.runtime_data

    def factory(data: AerohiveData) -> Iterable[tuple[str, Callable[[], Entity]]]:
        yield "refresh", lambda: AerohiveRefreshButton(coordinator)
        if data.cli == DIALECT_WING:  # read only for now: nothing that changes or restarts it
            yield "backup_config", lambda: AerohiveActionButton(coordinator, "backup_config", "mdi:content-save-cog", "async_backup_config")
            return
        yield "reboot", lambda: AerohiveRebootButton(coordinator)
        for key, icon, action in (
            ("save_config", "mdi:content-save", "async_save_config"),
            ("backup_config", "mdi:content-save-cog", "async_backup_config"),
            ("accept_config", "mdi:check-decagram", "async_accept_config"),
        ):
            yield key, lambda key=key, icon=icon, action=action: AerohiveActionButton(coordinator, key, icon, action)

        for port in data.poe_ports:
            yield f"poe_cycle_{port}", lambda port=port: AerohivePoeCycleButton(coordinator, port)

    async_add_dynamic_entities(coordinator, entry, async_add_entities, factory)


class AerohiveRebootButton(AerohiveEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "reboot"

    def __init__(self, coordinator: AerohiveCoordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        await self.coordinator.async_reboot()


class AerohivePoeCycleButton(AerohiveEntity, ButtonEntity):
    """Turn PoE off for 5 s and back on, e.g. to reboot a hung AP or camera."""

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AerohiveCoordinator, port: str) -> None:
        super().__init__(coordinator, f"poe_cycle_{port}")
        self._port = port
        self._attr_name = f"{port_label(port)} PoE power cycle"

    @property
    def available(self) -> bool:
        return super().available and self._port in self.coordinator.data.poe_ports

    async def async_press(self) -> None:
        await self.coordinator.async_power_cycle_poe(self._port)


class AerohiveActionButton(AerohiveEntity, ButtonEntity):
    """Save configuration / back up now / accept the current configuration."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AerohiveCoordinator, key: str, icon: str, action: str) -> None:
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._attr_icon = icon
        self._action = action

    async def async_press(self) -> None:
        await getattr(self.coordinator, self._action)()


class AerohiveRefreshButton(AerohiveEntity, ButtonEntity):
    """Read everything from the device now (also LLDP, health and the configuration)."""

    _attr_translation_key = "refresh"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: AerohiveCoordinator) -> None:
        super().__init__(coordinator, "refresh")

    @property
    def available(self) -> bool:
        return True  # also the way to retry right away when the device was unreachable

    async def async_press(self) -> None:
        await self.coordinator.async_refresh_now()
