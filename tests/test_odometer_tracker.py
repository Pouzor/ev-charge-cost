"""Integration test for persisting an odometer source across reloads."""

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant

from custom_components.ev_charge_cost.const import CONF_ODOMETER_ENTITY

from .helpers import ENERGY, KWH, POWER, W
from .helpers import advance as _advance
from .helpers import set_state as _set
from .helpers import setup_entry as _setup


async def test_odometer_source_change(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    old = "sensor.remaining_range"
    new = "sensor.odometer"
    km = {"unit_of_measurement": "km"}
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    _set(hass, old, 165, km)
    _set(hass, new, 3694, km)
    entry = await _setup(hass, **{CONF_ODOMETER_ENTITY: old})

    async def charge(meter: float) -> None:
        _set(hass, POWER, 3700, W)
        await _advance(hass, freezer, 600)
        _set(hass, ENERGY, meter, KWH)
        _set(hass, POWER, 0, W)
        await _advance(hass, freezer, 120)

    await charge(110)
    assert entry.runtime_data.machine.last_session.odometer_km == 165

    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ODOMETER_ENTITY: new}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await charge(115)
    tracker = entry.runtime_data
    assert tracker.history[0].odometer_km == 165
    assert tracker.machine.last_session.odometer_km == 3694
    assert tracker.machine.last_session.distance_km is None
    assert tracker.machine.totals.energy_kwh == 15
    assert tracker.machine.totals.cost == 3.75

    _set(hass, new, 3748, km)
    await hass.async_block_till_done()
    await charge(125)
    assert tracker.machine.last_session.distance_km == 54
