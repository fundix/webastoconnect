"""Entities stay with their output and their car, whatever these are called."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
import pytest
from pywebasto import WebastoDevice

import custom_components.webastoconnect as integration
from custom_components.webastoconnect.const import DOMAIN
from custom_components.webastoconnect.sensor import SENSORS, WebastoConnectSensor
from custom_components.webastoconnect.switch import SWITCHES, WebastoConnectSwitch

CAR = "ABC123"
OTHER_CAR = "XYZ789"
# Icons that all versions gave to these entities. Auxiliary outputs had none.
HEATER_ICON = "mdi:radiator-off"
MODE_ICON = "mdi:fan-off"
ENDS_ICON = "mdi:timer-outline"


def _output(line: str, name: str) -> dict:
    """Return one output the way the app backend reports it."""
    return {"line": line, "name": name, "icon": "", "state": "OFF", "timers": []}


def _car(
    heating: str = "",
    ventilation: str = "",
    *,
    ventilating: bool = False,
    aux1: str | None = None,
    aux2: str | None = None,
    reported: bool = True,
    car_id: str = CAR,
    name: str = "Car",
) -> WebastoDevice:
    """Return a car whose outputs have the given names."""
    heater, fan = _output("OUTH", heating), _output("OUTV", ventilation)
    active, inactive = (fan, heater) if ventilating else (heater, fan)
    aux = [
        _output(line, aux_name)
        for line, aux_name in (("OUT1", aux1), ("OUT2", aux2))
        if aux_name is not None
    ]
    device = WebastoDevice(car_id, name)
    device.app_data = {
        "id": car_id,
        "name": name,
        "temperature": "5C",
        "voltage": "12.6V",
        "outputs": [active, *aux] if reported else [],
        "disabled_outputs": [inactive] if reported else [],
    }
    return device


def _register(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_id: str,
    name: str,
    icon: str | None = None,
    *,
    car_id: str = CAR,
    renamed_to: str | None = None,
) -> None:
    """Register an entity the way version 1.2.4 did.

    An output that was renamed while Home Assistant was running kept the unique ID
    of its first name.
    """
    domain, object_id = entity_id.split(".")
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        domain,
        DOMAIN,
        slugify(f"{car_id}_{name}"),
        config_entry=entry,
        has_entity_name=True,
        original_icon=icon,
        original_name=renamed_to or name,
        suggested_object_id=object_id,
    )
    if created.entity_id != entity_id:
        registry.async_update_entity(created.entity_id, new_entity_id=entity_id)


async def _start(hass: HomeAssistant, entry: ConfigEntry, *cars: WebastoDevice) -> None:
    """Set up the integration with the cars that the cloud reports."""
    coordinator = SimpleNamespace(
        async_set_updated_data=Mock(),
        cloud=SimpleNamespace(
            connect=AsyncMock(),
            devices={car.device_id: car for car in cars},
            uses_webapi_session=False,
        ),
    )
    component = SimpleNamespace(
        file_path=str(Path(integration.__file__).parent), version="test"
    )
    with (
        patch.object(
            integration, "WebastoConnectUpdateCoordinator", return_value=coordinator
        ),
        patch.object(
            integration, "async_get_integration", AsyncMock(return_value=component)
        ),
    ):
        await integration._async_setup(hass, entry)


def _entity_id(
    hass: HomeAssistant, domain: str, key: str, car_id: str = CAR
) -> str | None:
    """Return the entity that belongs to an output."""
    return er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{car_id.lower()}-{key}"
    )


def _created_unique_ids(car: WebastoDevice) -> dict[str, str]:
    """Return the unique IDs of the entities created for a car."""
    coordinator = SimpleNamespace(
        config_entry=None, hass=None, cloud=SimpleNamespace(devices={CAR: car})
    )
    entities = [
        *(
            WebastoConnectSwitch(CAR, description, coordinator)
            for description in SWITCHES
        ),
        *(
            WebastoConnectSensor(CAR, description, coordinator)
            for description in SENSORS
            if description.key != "subscription_expiration"
        ),
    ]
    return {entity.entity_description.key: entity.unique_id for entity in entities}


@pytest.mark.parametrize(
    "car",
    [
        _car(),
        _car("Heater"),
        _car("Heater", ventilating=True),
        _car("Heater", "Fan", ventilating=True, aux1="Seat", aux2=""),
    ],
    ids=["unnamed", "named", "ventilating", "all named"],
)
def test_output_unique_ids_ignore_names_and_mode(car: WebastoDevice) -> None:
    """A rename in ThermoConnect or a change of mode must not make new entities."""
    unique_ids = _created_unique_ids(car)

    assert unique_ids["main_output"] == "abc123-main_output"
    assert unique_ids["aux1_output"] == "abc123-aux1_output"
    assert unique_ids["aux2_output"] == "abc123-aux2_output"
    assert unique_ids["main_output_end_time"] == "abc123-main_output_end_time"


def test_other_unique_ids_stay_the_same() -> None:
    """Entities with a fixed name must keep the unique IDs they always had."""
    unique_ids = _created_unique_ids(_car("Heater"))

    assert unique_ids["ventilation_mode"] == "abc123_ventilation_mode"
    assert unique_ids["temperature"] == "abc123_temperature"
    assert unique_ids["battery_voltage"] == "abc123_battery"
    assert unique_ids["next_enabled_timer"] == "abc123_next_start"


@pytest.mark.parametrize("new_name", ["Heater", "Topení"])
@pytest.mark.parametrize("old_name", ["Primary", "Burner", "🔥"])
@pytest.mark.asyncio
async def test_output_renamed_during_an_outage_keeps_its_entities(
    hass: HomeAssistant, entry: ConfigEntry, old_name: str, new_name: str
) -> None:
    """The integration did not run when the name changed in ThermoConnect."""
    _register(hass, entry, "switch.car_primary", old_name, HEATER_ICON)
    _register(hass, entry, "sensor.car_ends", f"{old_name} ends", ENDS_ICON)

    await _start(hass, entry, _car(new_name))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_primary"
    assert _entity_id(hass, "sensor", "main_output_end_time") == "sensor.car_ends"


@pytest.mark.asyncio
async def test_start_in_the_other_mode_keeps_the_entity(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The first start after the update may happen in ventilation mode."""
    _register(hass, entry, "switch.car_primary", "Heater", HEATER_ICON)

    await _start(hass, entry, _car("Heater", "Fan", ventilating=True))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_primary"


@pytest.mark.asyncio
async def test_entity_of_the_current_name_wins(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Version 1.2.4 made one entity per name and used that of the current one."""
    _register(hass, entry, "switch.car_heater", "Heater", HEATER_ICON)
    _register(hass, entry, "switch.car_fan", "Fan", HEATER_ICON)

    await _start(hass, entry, _car("Heater", "Fan"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"


@pytest.mark.asyncio
async def test_live_entity_wins_over_a_dead_one_with_its_name(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The live switch took over the name of a dead one after a change of mode."""
    _register(hass, entry, "switch.car_old", "Primary", HEATER_ICON)
    _register(hass, entry, "switch.car_primary", "Heater", HEATER_ICON)
    er.async_get(hass).async_update_entity(
        "switch.car_primary", original_name="Primary"
    )

    await _start(hass, entry, _car("Heater", ventilating=True))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_primary"


@pytest.mark.asyncio
async def test_sensor_follows_the_name_of_its_output(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The sensor of the other mode changed last, but it is not in use."""
    _register(hass, entry, "sensor.car_heater_ends", "Heater ends", ENDS_ICON)
    _register(hass, entry, "sensor.car_fan_ends", "Fan ends", ENDS_ICON)

    await _start(hass, entry, _car("Heater", "Fan"))

    assert (
        _entity_id(hass, "sensor", "main_output_end_time") == "sensor.car_heater_ends"
    )


@pytest.mark.asyncio
async def test_entity_left_behind_does_not_stop_the_next_start(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Only one of two entities can be moved, the other one stays as it is."""
    _register(hass, entry, "switch.car_old", "Primary", HEATER_ICON)
    _register(hass, entry, "switch.car_primary", "Heater", HEATER_ICON)

    for _ in range(3):
        await _start(hass, entry, _car("Heater"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_primary"
    left_behind = er.async_get(hass).async_get("switch.car_old")
    assert left_behind.unique_id == "abc123_primary"


@pytest.mark.asyncio
async def test_output_without_a_name_in_the_registry(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The cloud stopped reporting the outputs while version 1.2.4 was running."""
    _register(hass, entry, "switch.car_heater", "Heater", HEATER_ICON)
    _register(hass, entry, "switch.car_seat", "Seat")
    registry = er.async_get(hass)
    for entity_id in ("switch.car_heater", "switch.car_seat"):
        registry.async_update_entity(entity_id, original_name=False)

    await _start(hass, entry, _car("Heater", aux1="Seat"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"
    assert _entity_id(hass, "switch", "aux1_output") == "switch.car_seat"


@pytest.mark.asyncio
async def test_output_is_moved_when_the_cloud_reports_it(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The right entity can be found only when the name of the output is known."""
    _register(hass, entry, "switch.car_primary", "Heater", HEATER_ICON)
    _register(hass, entry, "switch.car_old", "Primary", HEATER_ICON)

    await _start(hass, entry, _car(reported=False))
    assert _entity_id(hass, "switch", "main_output") is None

    await _start(hass, entry, _car("Heater"))
    assert _entity_id(hass, "switch", "main_output") == "switch.car_primary"


@pytest.mark.asyncio
async def test_output_keeps_its_entity_on_the_next_starts(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Neither a restart nor a new name may turn the fixed IDs back."""
    _register(hass, entry, "switch.car_primary", "Heater", HEATER_ICON)
    await _start(hass, entry, _car("Heater"))

    await _start(hass, entry, _car("Heater", ventilating=True))
    await _start(hass, entry, _car("Hot"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_primary"


@pytest.mark.asyncio
async def test_unique_id_moves_only_once(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """HomeKit finds an accessory again only by its last unique ID."""
    _register(
        hass,
        entry,
        "switch.car_primary",
        "Heater",
        HEATER_ICON,
        renamed_to="Primary",
    )

    await _start(hass, entry, _car("Heater", ventilating=True))

    entity = er.async_get(hass).async_get("switch.car_primary")
    assert entity.unique_id == "abc123-main_output"
    assert entity.previous_unique_id == "abc123_heater"


@pytest.mark.parametrize("ventilating", [False, True])
@pytest.mark.asyncio
async def test_main_output_never_takes_an_auxiliary_output(
    hass: HomeAssistant, entry: ConfigEntry, ventilating: bool
) -> None:
    """An automation for a fan must not end up starting the heater."""
    _register(hass, entry, "switch.car_fan", "Fan")

    await _start(
        hass, entry, _car("Heater", "fan", aux1="Fan", ventilating=ventilating)
    )

    assert _entity_id(hass, "switch", "aux1_output") == "switch.car_fan"
    assert _entity_id(hass, "switch", "main_output") is None


@pytest.mark.asyncio
async def test_auxiliary_output_never_takes_the_main_output(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """An automation that turns the heater off must not miss it."""
    _register(hass, entry, "switch.car_heater", "Heater", HEATER_ICON)

    await _start(hass, entry, _car("Heater", aux1="Heater"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"
    assert _entity_id(hass, "switch", "aux1_output") is None


@pytest.mark.asyncio
async def test_auxiliary_output_never_takes_a_dead_main_output(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The heater left an entity behind that is called like the auxiliary output."""
    _register(hass, entry, "switch.car_heater", "Heater", HEATER_ICON)
    _register(hass, entry, "switch.car_fan", "Fan", HEATER_ICON)

    await _start(hass, entry, _car("Heater", "Fan", aux1="Fan"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"
    assert _entity_id(hass, "switch", "aux1_output") is None


@pytest.mark.asyncio
async def test_auxiliary_output_called_main_output_stays_what_it_is(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """No name may produce the unique ID of another output."""
    _register(hass, entry, "switch.car_relay", "Main output")

    await _start(hass, entry, _car("Heater", aux1="Main output"))

    assert _entity_id(hass, "switch", "aux1_output") == "switch.car_relay"
    assert _entity_id(hass, "switch", "main_output") is None


@pytest.mark.parametrize("ventilating", [False, True])
@pytest.mark.asyncio
async def test_main_output_never_takes_the_mode_switch(
    hass: HomeAssistant, entry: ConfigEntry, ventilating: bool
) -> None:
    """Changing the mode must not end up starting the heater."""
    _register(hass, entry, "switch.car_mode", "Ventilation Mode", MODE_ICON)

    await _start(
        hass, entry, _car("Heater", "Ventilation mode", ventilating=ventilating)
    )

    registry = er.async_get(hass)
    assert registry.async_get("switch.car_mode").unique_id == "abc123_ventilation_mode"
    assert _entity_id(hass, "switch", "main_output") is None


@pytest.mark.asyncio
async def test_auxiliary_outputs_with_one_name_do_not_swap(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Version 1.2.4 could register only the first of two outputs with one name."""
    _register(hass, entry, "switch.car_seat", "Seat")

    await _start(hass, entry, _car("Heater", aux1="Seat", aux2="Seat"))

    assert _entity_id(hass, "switch", "aux1_output") == "switch.car_seat"
    assert _entity_id(hass, "switch", "aux2_output") is None


@pytest.mark.asyncio
async def test_auxiliary_outputs_that_cannot_be_told_apart_are_not_guessed(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """An unavailable switch is better than one that moves the wrong relay."""
    _register(hass, entry, "switch.car_fan", "Fan")
    _register(hass, entry, "switch.car_seat", "Seat", renamed_to="Fan")

    await _start(hass, entry, _car("Heater", aux1="Fan", aux2="Fan"))

    assert _entity_id(hass, "switch", "aux1_output") is None
    assert _entity_id(hass, "switch", "aux2_output") is None


@pytest.mark.asyncio
async def test_missing_auxiliary_output_does_not_take_an_entity(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Only the second output is used, and it is called like the first one."""
    _register(hass, entry, "switch.car_output_1", "Output 1")

    await _start(hass, entry, _car("Heater", aux2="Output 1"))

    assert _entity_id(hass, "switch", "aux2_output") == "switch.car_output_1"


@pytest.mark.asyncio
async def test_auxiliary_output_is_found_by_its_last_name(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The first name of one output may be the current name of the other one."""
    _register(hass, entry, "switch.car_seat", "Fan", renamed_to="Seat")

    await _start(hass, entry, _car("Heater", aux1="Fan", aux2="Seat"))

    assert _entity_id(hass, "switch", "aux2_output") == "switch.car_seat"
    assert _entity_id(hass, "switch", "aux1_output") is None


@pytest.mark.parametrize("number", [1, 2])
@pytest.mark.asyncio
async def test_unnamed_auxiliary_output_can_get_a_name(
    hass: HomeAssistant, entry: ConfigEntry, number: int
) -> None:
    """An output without a name was called by its number."""
    _register(hass, entry, "switch.car_relay", f"Output {number}")

    await _start(hass, entry, _car("Heater", **{f"aux{number}": "Seat"}))

    assert _entity_id(hass, "switch", f"aux{number}_output") == "switch.car_relay"


@pytest.mark.parametrize(
    ("name", "other_name"),
    [("Audi", "Audi"), ("Audi", "Audi A4"), ("Caravan", "Car"), ("T6", "VW T6")],
)
@pytest.mark.asyncio
async def test_cars_with_similar_names_keep_their_entities(
    hass: HomeAssistant, entry: ConfigEntry, name: str, other_name: str
) -> None:
    """A switch must never start the heater of another car, on any start."""
    first = _car("Heater", name=name)
    second = _car("Heater", name=other_name, car_id=OTHER_CAR)
    entity_id = f"switch.{slugify(name)}_heater"
    other_entity_id = f"switch.{slugify(other_name)}_heater_b"
    _register(hass, entry, entity_id, "Heater", HEATER_ICON)

    await _start(hass, entry, first)
    # The second car joins the account later.
    _register(hass, entry, other_entity_id, "Heater", HEATER_ICON, car_id=OTHER_CAR)
    for cars in ((first, second), (second, first), (first, second)):
        await _start(hass, entry, *cars)

        assert _entity_id(hass, "switch", "main_output") == entity_id
        assert _entity_id(hass, "switch", "main_output", OTHER_CAR) == other_entity_id


@pytest.mark.asyncio
async def test_car_missing_for_one_start_keeps_its_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The name of the car that is left is a part of the name of the missing one."""
    first = _car("Heater", "Fan", name="Audi", ventilating=True)
    second = _car("Burner", name="Audi A4", car_id=OTHER_CAR)
    _register(hass, entry, "switch.audi_heater", "Heater", HEATER_ICON)
    _register(
        hass, entry, "switch.audi_a4_burner", "Burner", HEATER_ICON, car_id=OTHER_CAR
    )

    for cars in ((first,), (first, second), (first,), (first, second)):
        await _start(hass, entry, *cars)

    assert _entity_id(hass, "switch", "main_output") == "switch.audi_heater"
    assert (
        _entity_id(hass, "switch", "main_output", OTHER_CAR) == "switch.audi_a4_burner"
    )


@pytest.mark.asyncio
async def test_replaced_unit_keeps_the_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The same car reports with a new ID after the repair of its unit."""
    _register(hass, entry, "switch.car_heater", "Heater", HEATER_ICON, car_id=OTHER_CAR)
    _register(hass, entry, "sensor.car_battery", "Battery", car_id=OTHER_CAR)

    await _start(hass, entry, _car("Heater"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"
    battery = er.async_get(hass).async_get("sensor.car_battery")
    assert battery.unique_id == "abc123_battery"


@pytest.mark.parametrize("order", [1, -1], ids=["new car first", "new car last"])
@pytest.mark.asyncio
async def test_car_without_an_entity_does_not_take_that_of_another_car(
    hass: HomeAssistant, entry: ConfigEntry, order: int
) -> None:
    """A new car joins an account whose other car has its entities already."""
    _register(hass, entry, "switch.car_heater", "Heater", HEATER_ICON, car_id=OTHER_CAR)
    cars = [_car("Heater"), _car("Heater", car_id=OTHER_CAR)]

    await _start(hass, entry, *cars[::order])

    assert _entity_id(hass, "switch", "main_output") is None
    assert _entity_id(hass, "switch", "main_output", OTHER_CAR) == "switch.car_heater"


@pytest.mark.asyncio
async def test_entity_registered_by_another_account_is_kept(
    hass: HomeAssistant, entry: ConfigEntry, other_entry: ConfigEntry
) -> None:
    """Two accounts can share a car, only one of them owns its entities."""
    _register(hass, other_entry, "switch.car_heater", "Heater", HEATER_ICON)

    await _start(hass, entry, _car("Heater"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"


@pytest.mark.asyncio
async def test_entities_of_other_integrations_stay_untouched(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Another integration may use the ID of the car as well."""
    er.async_get(hass).async_get_or_create(
        "switch",
        "other",
        "abc123_heater",
        original_icon=HEATER_ICON,
        original_name="Heater",
        suggested_object_id="car_heater",
    )

    await _start(hass, entry, _car("Heater"))

    entity = er.async_get(hass).async_get("switch.car_heater")
    assert entity.unique_id == "abc123_heater"


@pytest.mark.asyncio
async def test_entities_from_before_1_0_are_migrated(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Release 0.2.2 used the ID of the config entry instead of that of the car."""
    registry = er.async_get(hass)
    for entity_id, unique_id, name, icon in (
        ("switch.car_heater", "output_entry_1", "Heater", HEATER_ICON),
        ("switch.car_seat", "aux1_entry_1", "Seat", None),
        ("sensor.car_temperature", "temperature_entry_1", "Temperature", "mdi:x"),
    ):
        domain, object_id = entity_id.split(".")
        registry.async_get_or_create(
            domain,
            DOMAIN,
            unique_id,
            config_entry=entry,
            original_icon=icon,
            original_name=name,
            suggested_object_id=object_id,
        )

    await _start(hass, entry, _car("Heater", aux1="Seat"))

    assert _entity_id(hass, "switch", "main_output") == "switch.car_heater"
    assert _entity_id(hass, "switch", "aux1_output") == "switch.car_seat"
    temperature = registry.async_get("sensor.car_temperature")
    assert temperature.unique_id == "abc123_temperature"


@pytest.mark.asyncio
async def test_replaced_unit_with_a_dead_entity_does_not_stop_the_start(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Both entities of the output had the same name in the end."""
    _register(hass, entry, "switch.car_old", "Primary", HEATER_ICON, car_id=OTHER_CAR)
    _register(
        hass,
        entry,
        "switch.car_primary",
        "Heater",
        HEATER_ICON,
        car_id=OTHER_CAR,
        renamed_to="Primary",
    )

    await _start(hass, entry, _car("Heater", ventilating=True))

    assert _entity_id(hass, "switch", "main_output") is not None
