"""Pytest configuration for local integration tests."""

from collections.abc import AsyncIterator
import sys
from pathlib import Path
from types import MappingProxyType

from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    """Return a Home Assistant core with real, empty registries."""
    core = HomeAssistant(str(tmp_path))
    loader.async_setup(core)
    core.config_entries = ConfigEntries(core, {})
    assert await async_load_base_functionality(core)
    yield core
    await core.async_stop(force=True)


def _add_config_entry(hass: HomeAssistant, entry_id: str) -> ConfigEntry:
    """Return a config entry known to Home Assistant."""
    config_entry = ConfigEntry(
        data={},
        discovery_keys=MappingProxyType({}),
        domain="webastoconnect",
        entry_id=entry_id,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Car",
        unique_id=None,
        version=1,
    )
    hass.config_entries._entries[entry_id] = config_entry  # noqa: SLF001
    return config_entry


@pytest.fixture
def entry(hass: HomeAssistant) -> ConfigEntry:
    """Return the config entry of an account."""
    return _add_config_entry(hass, "entry-1")


@pytest.fixture
def other_entry(hass: HomeAssistant) -> ConfigEntry:
    """Return the config entry of another account."""
    return _add_config_entry(hass, "entry-2")
