"""The device in Home Assistant follows its name in ThermoConnect."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
import pytest

import custom_components.webastoconnect as integration
from custom_components.webastoconnect.const import DOMAIN


@pytest.mark.asyncio
async def test_device_is_renamed_without_the_removed_lookup(
    hass: HomeAssistant, entry: ConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Home Assistant 2027.8 has no async_get_device any more."""
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "ABC123")},
        name="Old name",
    )
    monkeypatch.delattr(dr.DeviceRegistry, "async_get_device")

    await integration._async_update_device_registry_name(
        hass, entry, "ABC123", "New name"
    )

    assert registry.async_get(device.id).name == "New name"


@pytest.mark.asyncio
async def test_only_the_car_of_the_account_is_renamed(
    hass: HomeAssistant, entry: ConfigEntry, other_entry: ConfigEntry
) -> None:
    """Other cars of the account and other accounts keep their names."""
    registry = dr.async_get(hass)
    devices = {
        name: registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, car_id)},
            name=name,
        ).id
        for name, config_entry, car_id in (
            ("Second car", entry, "XYZ789"),
            ("Car", entry, "ABC123"),
            ("Friend's car", other_entry, "QQQ111"),
        )
    }

    await integration._async_update_device_registry_name(hass, entry, "ABC123", "New")

    names = {old: registry.async_get(id).name for old, id in devices.items()}
    assert names == {
        "Second car": "Second car",
        "Car": "New",
        "Friend's car": "Friend's car",
    }
