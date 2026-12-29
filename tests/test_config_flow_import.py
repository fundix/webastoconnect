"""The config flow must not depend on constants Home Assistant is removing."""

from importlib.util import module_from_spec, spec_from_file_location

from homeassistant import config_entries
import pytest

from custom_components.webastoconnect import config_flow
from custom_components.webastoconnect.const import DOMAIN


def test_config_flow_loads_without_connection_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Home Assistant 2027.5 has no CONN_CLASS constants any more."""
    # Newer versions keep the constant only under its deprecated name.
    for name in ("_DEPRECATED_CONN_CLASS_CLOUD_POLL", "CONN_CLASS_CLOUD_POLL"):
        monkeypatch.delattr(config_entries, name, raising=False)
    # Loading the module again registers its flow, put the original one back.
    monkeypatch.setitem(
        config_entries.HANDLERS, DOMAIN, config_entries.HANDLERS[DOMAIN]
    )
    spec = spec_from_file_location(
        f"{config_flow.__name__}_again", config_flow.__file__
    )
    module = module_from_spec(spec)

    spec.loader.exec_module(module)

    assert issubclass(module.WebastoConnectConfigFlow, config_entries.ConfigFlow)
