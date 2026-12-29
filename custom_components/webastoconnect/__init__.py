"""Add Webasto ThermoConnect support to Home Assistant."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any, TypeAlias

from aiohttp import ClientError
from homeassistant.components.lovelace.const import (
    CONF_RESOURCE_TYPE_WS,
    LOVELACE_DATA,
    MODE_STORAGE,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_TYPE, CONF_URL, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_integration
from homeassistant.util import slugify as util_slugify
from pywebasto import WebastoDevice
from pywebasto.enums import Request
from pywebasto.exceptions import InvalidRequestException, UnauthorizedException

try:
    from pywebasto.exceptions import (
        ForbiddenException,
        InvalidResponseException,
        TooManyRequestsException,
    )
except ImportError:
    ForbiddenException = InvalidRequestException
    InvalidResponseException = InvalidRequestException
    TooManyRequestsException = InvalidRequestException

from .api import WebastoConnectUpdateCoordinator
from .base import output_unique_id, webasto_device_name
from .card_install import ensure_card_installed
from .const import CARD_FILENAME, CARD_WWW_SUBDIR, DOMAIN, PLATFORMS, STARTUP
from .services import async_register_services, async_unregister_services

LOGGER = logging.getLogger(__name__)
# The cloud cannot be reached or its answer makes no sense, later it may work again.
TEMPORARY_ERRORS = (
    ClientError,
    InvalidRequestException,
    InvalidResponseException,
    UnicodeDecodeError,
)
PENDING_APPROVAL_ISSUE_ID = "pending_approval"
RATE_LIMIT_RETRY_SECONDS = 300
# The icon of the sensor that shows when the main output ends, in all versions.
END_TIME_ICON = "mdi:timer-outline"


@dataclass(slots=True)
class WebastoRuntimeData:
    """Runtime data for the Webasto config entry."""

    coordinator: WebastoConnectUpdateCoordinator
    update_listener: Callable[[], None]


WebastoConfigEntry: TypeAlias = ConfigEntry[WebastoRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: WebastoConfigEntry) -> bool:
    """Set up cloud API connector from a config entry."""
    coordinator = await _async_setup(hass, entry)
    async_register_services(hass)
    update_listener = entry.add_update_listener(async_reload_entry)
    entry.runtime_data = WebastoRuntimeData(
        coordinator=coordinator,
        update_listener=update_listener,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_migrate_unique_ids(
    hass: HomeAssistant,
    heater_id: int,
    heater_name: str,
    entry: ConfigEntry,
    car_ids: Iterable[int],
) -> None:
    """Migrate unique IDs to new format.

    This is for updates from before version 1.0 and for a unit that was replaced and
    has a new ID. In both cases the car has no entities of its own yet. Entities are
    found by the name of the car here, which may be a part of another car's name.
    """
    registry = er.async_get(hass)
    if any(
        entity_entry.platform == DOMAIN
        and entity_entry.unique_id.startswith(util_slugify(str(heater_id)))
        for entity_entry in registry.entities.values()
    ):
        return
    migrated = tuple(util_slugify(str(car_id)) for car_id in car_ids)

    @callback
    def _async_migrator(entity_entry: er.RegistryEntry) -> dict[str, Any] | None:
        """Migrate an entity's unique ID."""
        updates = None
        entity_unique_id = entity_entry.unique_id
        entity_name = entity_entry.original_name

        if entity_unique_id.startswith(migrated):
            return None

        if heater_name.lower() not in str(entity_entry.suggested_object_id):
            LOGGER.debug(
                "Skipping entity '%s' during migration, heater name '%s' not found in '%s'",
                entity_entry.entity_id,
                heater_name.lower(),
                entity_entry.suggested_object_id,
            )
            return None

        new_unique_id = util_slugify(f"{heater_id}_{entity_name}")

        if entity_unique_id == new_unique_id:
            LOGGER.debug(
                "No migration needed for entity '%s' with unique_id '%s'",
                entity_entry.entity_id,
                entity_unique_id,
            )
            return None

        if registry.async_get_entity_id(entity_entry.domain, DOMAIN, new_unique_id):
            LOGGER.debug(
                "Skipping entity '%s' during migration, unique_id '%s' is already used",
                entity_entry.entity_id,
                new_unique_id,
            )
            return None

        LOGGER.debug(
            "Migrating entity '%s' unique_id from '%s' to '%s'",
            entity_entry.entity_id,
            entity_unique_id,
            new_unique_id,
        )
        updates = {"new_unique_id": new_unique_id}

        return updates

    await er.async_migrate_entries(
        hass,
        entry.entry_id,
        _async_migrator,
    )


@callback
def _async_migrate_output_unique_ids(
    hass: HomeAssistant, device: WebastoDevice
) -> None:
    """Give the outputs of a car unique IDs that do not depend on their names.

    Up to version 1.2.4 these were built from the names in ThermoConnect. Heating
    and ventilation have a name each, although they are the same output.
    """
    registry = er.async_get(hass)
    car_id = util_slugify(str(device.device_id))
    entries = [
        entity_entry
        for entity_entry in registry.entities.values()
        if entity_entry.platform == DOMAIN
        and f"{entity_entry.unique_id}_".startswith(f"{car_id}_")
        and entity_entry.unique_id != f"{car_id}_ventilation_mode"
    ]

    def called(entity_entry: er.RegistryEntry, *names: str | bool) -> bool:
        """Return whether the integration last registered one of these names."""
        # An output that was no longer reported lost its name, but not its unique ID.
        last_name = (
            util_slugify(entity_entry.original_name)
            if entity_entry.original_name
            else entity_entry.unique_id.removeprefix(f"{car_id}_")
        )
        return last_name in [util_slugify(name) for name in names if name]

    # A name does not prove which output an entity belongs to, and the entity of
    # another one must never start the heater. But only the main output had an icon.
    switches = [entry for entry in entries if entry.domain == Platform.SWITCH]
    main = [entry for entry in switches if entry.original_icon]
    auxiliary = [entry for entry in switches if not entry.original_icon]
    end_time = [entry for entry in entries if entry.original_icon == END_TIME_ICON]

    # The names are False for outputs that the cloud does not report.
    main_name = device.output_main_name
    aux1_name, aux2_name = device.output_aux1_name, device.output_aux2_name
    aux1 = [entry for entry in auxiliary if called(entry, aux1_name, "Output 1")]
    aux2 = [entry for entry in auxiliary if called(entry, aux2_name, "Output 2")]
    if len([entry for entry in aux1 if entry in aux2]) > 1:
        # Both have the same name. Better no switch than one for the wrong relay.
        aux1 = aux2 = []

    migrated = set()
    for domain, key, name, candidates in (
        (Platform.SWITCH, "main_output", main_name, main),
        (Platform.SENSOR, "main_output_end_time", f"{main_name} ends", end_time),
        (Platform.SWITCH, "aux1_output", aux1_name, aux1),
        (Platform.SWITCH, "aux2_output", aux2_name, aux2),
    ):
        unique_id = output_unique_id(device.device_id, key)
        candidates = [entry for entry in candidates if entry.id not in migrated]
        if (
            not name
            or not candidates
            or registry.async_get_entity_id(domain, DOMAIN, unique_id)
        ):
            continue
        # A new name could leave the former entity behind. Version 1.2.4 would use
        # the one with the current name, of the others the last used changed last.
        in_use = max(
            candidates,
            key=lambda entry, name=name: (called(entry, name), entry.modified_at),
        )
        LOGGER.debug(
            "Migrating output '%s' unique_id from '%s' to '%s'",
            in_use.entity_id,
            in_use.unique_id,
            unique_id,
        )
        registry.async_update_entity(in_use.entity_id, new_unique_id=unique_id)
        migrated.add(in_use.id)


async def _async_update_device_registry_name(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_id: int,
    device_name: str,
) -> None:
    """Update the device registry name."""
    device_registry = dr.async_get(hass)
    device_entry = next(
        (
            device
            for device in dr.async_entries_for_config_entry(
                device_registry, entry.entry_id
            )
            if (DOMAIN, str(device_id)) in device.identifiers
        ),
        None,
    )
    if device_entry is None or device_entry.name_by_user is not None:
        return
    if device_entry.name == device_name:
        return

    device_registry.async_update_device(device_entry.id, name=device_name)


def _device_names_from_webapi_data(data: dict[str, Any]) -> dict[str, str]:
    """Return device names from webapi data."""
    names = {}
    if data.get("id") and data.get("alias"):
        names[str(data["id"])] = str(data["alias"])

    for device in data.get("account_info", {}).get("devices", []):
        if isinstance(device, dict):
            device_id = (
                device.get("id") or device.get("device_id") or device.get("dev_id")
            )
            device_name = device.get("name") or device.get("alias")
        else:
            device_id = device[0] if len(device) > 0 else None
            device_name = device[1] if len(device) > 1 else None
        if device_id and device_name:
            names[str(device_id)] = str(device_name)

    return names


async def _async_webapi_device_names(
    coordinator: WebastoConnectUpdateCoordinator,
) -> dict[str, str]:
    """Fetch device names from webapi when available."""
    if not coordinator.cloud.uses_webapi_session:
        return {}

    try:
        data = await coordinator.cloud._call(Request.GET_DATA_NOPOLL)  # noqa: SLF001
    except (
        *TEMPORARY_ERRORS,
        ForbiddenException,
        TooManyRequestsException,
        UnauthorizedException,
    ) as err:
        names = _known_device_names(coordinator)
        if not names.keys() >= coordinator.cloud.devices.keys():
            # The entity IDs of a new car are made from its name.
            raise
        LOGGER.debug("Could not fetch Webasto webapi device names: %s", err)
        return names

    if not isinstance(data, dict):
        return {}

    return _device_names_from_webapi_data(data)


def _known_device_names(coordinator: WebastoConnectUpdateCoordinator) -> dict[str, str]:
    """Return the device names from the last start."""
    return {
        identifier: device.name
        for device in dr.async_entries_for_config_entry(
            dr.async_get(coordinator.hass), coordinator.config_entry.entry_id
        )
        for domain, identifier in device.identifiers
        if domain == DOMAIN and device.name
    }


async def _async_setup(
    hass: HomeAssistant, entry: WebastoConfigEntry
) -> WebastoConnectUpdateCoordinator:
    """Set up the integration using a config entry."""
    integration = await async_get_integration(hass, DOMAIN)
    LOGGER.info(
        STARTUP,
        integration.version,
    )
    LOGGER.debug(
        "Checking Webasto Connect Card installation status for /local/webastoconnect/%s",
        CARD_FILENAME,
    )
    installed, card_version, card_hash = await hass.async_add_executor_job(
        ensure_card_installed,
        Path(integration.file_path),
        Path(hass.config.path("www")),
    )
    if installed:
        LOGGER.info(
            "Installed Webasto Connect Card v%s at /local/webastoconnect/%s",
            card_version,
            CARD_FILENAME,
        )
    elif card_version is None:
        LOGGER.warning(
            "Webasto Connect Card assets not found in integration package; skipping install"
        )
    else:
        LOGGER.debug(
            "Webasto Connect Card already up to date (v%s) at /local/webastoconnect/%s",
            card_version,
            CARD_FILENAME,
        )
    await _async_ensure_lovelace_card_resource(hass, card_hash)

    coordinator = WebastoConnectUpdateCoordinator(hass, entry, integration.version)
    try:
        await coordinator.cloud.connect()
        LOGGER.debug(
            "Connected to Webasto API for %s",
            entry.options.get(CONF_EMAIL, entry.data.get(CONF_EMAIL)),
        )
        webapi_device_names = await _async_webapi_device_names(coordinator)
    except UnauthorizedException:
        await coordinator.cloud.close()
        raise ConfigEntryAuthFailed("Invalid email or password specified") from None
    except ForbiddenException as err:
        await coordinator.cloud.close()
        raise ConfigEntryError(f"Webasto API rejected setup request: {err}") from err
    except TEMPORARY_ERRORS as err:
        await coordinator.cloud.close()
        raise ConfigEntryNotReady(
            f"Error connecting to the API - try again later: {err}"
        ) from err
    except TooManyRequestsException as err:
        await coordinator.cloud.close()
        rate_limited = ConfigEntryNotReady(f"Rate limited - try again later: {err}")
        # Older Home Assistant versions ignore this and use their usual delays.
        rate_limited.retry_after = RATE_LIMIT_RETRY_SECONDS
        raise rate_limited from err

    coordinator.device_names = webapi_device_names

    pending_devices = [
        device
        for device in coordinator.cloud.devices.values()
        if getattr(device, "pending_approval", False)
    ]
    if pending_devices:
        devices = ", ".join(
            webasto_device_name(
                device,
                webapi_device_names.get(str(device.device_id)),
            )
            for device in pending_devices
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            PENDING_APPROVAL_ISSUE_ID,
            data={"entry_id": entry.entry_id},
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pending_approval",
            translation_placeholders={"devices": devices},
        )
        await coordinator.cloud.close()
        raise ConfigEntryError(
            "Webasto device association is pending approval in the ThermoConnect app"
        )

    ir.async_delete_issue(hass, DOMAIN, PENDING_APPROVAL_ISSUE_ID)

    if coordinator.cloud.devices:
        # connect() already hydrated device state, avoid an immediate duplicate update call.
        coordinator.async_set_updated_data(None)
    else:
        try:
            await coordinator.async_config_entry_first_refresh()
        except Exception:
            await coordinator.cloud.close()
            raise

    for id, device in coordinator.cloud.devices.items():
        device_name = webasto_device_name(device, webapi_device_names.get(str(id)))
        LOGGER.debug("Found device: %s", device_name)
        await _async_update_device_registry_name(hass, entry, id, device_name)
        # Migrate unique IDs
        await _async_migrate_unique_ids(
            hass, id, device_name, entry, coordinator.cloud.devices
        )
        _async_migrate_output_unique_ids(hass, device)

    return coordinator


async def _async_ensure_lovelace_card_resource(
    hass: HomeAssistant, card_hash: str | None
) -> None:
    """Ensure the Webasto Connect card resource exists in Lovelace storage mode."""
    resource_base_url = f"/local/{CARD_WWW_SUBDIR}/{CARD_FILENAME}"
    resource_url = (
        f"{resource_base_url}?v={card_hash}" if card_hash else resource_base_url
    )

    if (lovelace_data := hass.data.get(LOVELACE_DATA)) is None:
        LOGGER.debug(
            "Lovelace not loaded yet; cannot auto-register resource %s", resource_url
        )
        return

    if lovelace_data.resource_mode != MODE_STORAGE:
        LOGGER.debug(
            "Lovelace resource mode is '%s'; skipping auto-registration of %s",
            lovelace_data.resource_mode,
            resource_url,
        )
        return

    resources = lovelace_data.resources
    for resource in resources.async_items() or []:
        existing_url = resource.get(CONF_URL) or ""
        existing_base_url = existing_url.split("?", 1)[0]
        if existing_base_url != resource_base_url:
            continue

        update_data: dict[str, str] = {}
        if resource.get(CONF_URL) != resource_url:
            update_data[CONF_URL] = resource_url
        if resource.get(CONF_TYPE) != "module":
            update_data[CONF_RESOURCE_TYPE_WS] = "module"

        if update_data:
            await resources.async_update_item(resource["id"], update_data)
            LOGGER.info("Updated Lovelace resource to %s", resource_url)
        else:
            LOGGER.debug("Lovelace resource already present for %s", resource_url)
        return

    await resources.async_create_item(
        {CONF_URL: resource_url, CONF_RESOURCE_TYPE_WS: "module"}
    )
    LOGGER.info("Created Lovelace resource for %s", resource_url)


async def async_unload_entry(hass: HomeAssistant, entry: WebastoConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        await entry.runtime_data.coordinator.cloud.close()
        entry.runtime_data.update_listener()
        loaded_entries = [
            config_entry
            for config_entry in hass.config_entries.async_entries(DOMAIN)
            if config_entry.state is ConfigEntryState.LOADED
            and config_entry.entry_id != entry.entry_id
        ]
        if not loaded_entries:
            async_unregister_services(hass)
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: WebastoConfigEntry) -> None:
    """Reload config entry."""
    await hass.config_entries.async_reload(entry.entry_id)
