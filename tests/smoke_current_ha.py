"""Load every module on the installed Home Assistant and read the climate entity's state.

The pytest plugin lags behind Home Assistant, so this runs without it:
    python tests/smoke_current_ha.py
"""

import asyncio
import importlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import warnings

sys.path.insert(0, str(Path(__file__).parent.parent))

from homeassistant.components.climate import ClimateEntity  # noqa: E402
from homeassistant.const import __version__  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402

PACKAGE = "custom_components.salus_rt310i"
for name in ("config_flow", "binary_sensor", "sensor", "climate"):
    importlib.import_module(f"{PACKAGE}.{name}")
climate = sys.modules[f"{PACKAGE}.climate"]
sensor = sys.modules[f"{PACKAGE}.sensor"]
coordinator = sys.modules[f"{PACKAGE}.coordinator"]
api = sys.modules[f"{PACKAGE}.api"]

VALUES = {"A84": "1936", "A85": "2150", "A87": "1", "A88": "1", "A89": "0", "A92": "0", "S09": "900", "S10": "0"}


async def main() -> None:
    hass = HomeAssistant(tempfile.mkdtemp())
    try:
        state = coordinator.SalusState({k: api.Attribute(v, 1) for k, v in VALUES.items()}, True)
        fake = SimpleNamespace(
            data=state, device=api.Device("1", "SRT1", "386"), last_update_success=True, config_entry=None
        )
        entity = climate.SalusClimate(fake)
        entity.hass = hass
        attributes = {**entity.capability_attributes, **entity.state_attributes}
        print(__version__, entity.state, attributes)
        assert entity.state == "auto"
        assert attributes["current_temperature"] == 19.4
        assert attributes["temperature"] == 21.5
        assert (attributes["min_temp"], attributes["max_temp"]) == (5, 35)
        assert attributes["preset_mode"] == "temporary_override"
        assert {"schedule", "thermostat_time"} <= entity._Entity__combined_unrecorded_attributes
        description = next(d for d in sensor.SENSORS if d.key == "heating_rate")
        assert sensor.SalusSensor(fake, description).native_value == 100
        fake.data = coordinator.SalusState({"A87": api.Attribute("0", 1)}, True)
        assert sensor.SalusSensor(fake, description).native_value == 0
        fake.data = coordinator.SalusState({}, True)
        assert sensor.SalusSensor(fake, description).native_value is None
        assert climate.NATIVE_TEMPERATURE_API == hasattr(ClimateEntity, "native_current_temperature")
        print("native temperature API:", climate.NATIVE_TEMPERATURE_API)
    finally:
        await hass.async_stop(force=True)


warnings.simplefilter("default")
asyncio.run(main())
