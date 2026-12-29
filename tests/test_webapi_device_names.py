"""The app backend reports cars without their names, these need another request."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import ClientPayloadError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
import pytest
from pywebasto.exceptions import (
    ForbiddenException,
    InvalidRequestException,
    InvalidResponseException,
    TooManyRequestsException,
    UnauthorizedException,
)

from custom_components.webastoconnect import _async_webapi_device_names
from custom_components.webastoconnect.const import DOMAIN

# Made anew in every test. An exception keeps the frames it went through, and with
# them the whole core of Home Assistant.
ERRORS = {
    "cut off": lambda: ClientPayloadError("cut off"),
    "forbidden": lambda: ForbiddenException("403"),
    "unreachable": lambda: InvalidRequestException("503"),
    "invalid answer": lambda: InvalidResponseException("no JSON"),
    "rate limit": lambda: TooManyRequestsException("429"),
    "signed out": lambda: UnauthorizedException("401"),
    "not UTF-8": lambda: UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "error page"),
}


def _coordinator(
    hass: HomeAssistant, entry: ConfigEntry, call: AsyncMock, *car_ids: str
) -> SimpleNamespace:
    """Return a coordinator whose cloud answers with the given call."""
    return SimpleNamespace(
        hass=hass,
        config_entry=entry,
        cloud=SimpleNamespace(
            uses_webapi_session=True, _call=call, devices=dict.fromkeys(car_ids)
        ),
    )


def _remember(hass: HomeAssistant, entry: ConfigEntry, car_id: str, name: str) -> None:
    """Register the device of a car the way an earlier start did."""
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, car_id)}, name=name
    )


@pytest.mark.asyncio
async def test_names_come_from_the_answer(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """The alias of the account's car is its name."""
    call = AsyncMock(return_value={"id": "123", "alias": "Car"})

    names = await _async_webapi_device_names(_coordinator(hass, entry, call, "123"))

    assert names == {"123": "Car"}


@pytest.mark.parametrize("kind", ERRORS)
@pytest.mark.asyncio
async def test_known_names_are_kept_when_the_request_fails(
    hass: HomeAssistant, entry: ConfigEntry, kind: str
) -> None:
    """The car must not be called by its ID until the next start."""
    _remember(hass, entry, "123", "Car")
    error = ERRORS[kind]()
    call = AsyncMock(side_effect=error)

    names = await _async_webapi_device_names(_coordinator(hass, entry, call, "123"))

    assert names == {"123": "Car"}


@pytest.mark.parametrize("kind", ERRORS)
@pytest.mark.asyncio
async def test_setup_waits_for_the_name_of_a_new_car(
    hass: HomeAssistant, entry: ConfigEntry, kind: str
) -> None:
    """The entity IDs are made from the name on the first start and stay."""
    _remember(hass, entry, "123", "Car")
    error = ERRORS[kind]()
    call = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await _async_webapi_device_names(_coordinator(hass, entry, call, "123", "456"))
