"""Integration-wide services targeting one charge point."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_COST,
    ATTR_DURATION,
    ATTR_ENERGY_KWH,
    ATTR_ODOMETER_KM,
    ATTR_START,
    DOMAIN,
)
from .session import ManualEntryError
from .tracker import ChargeTracker
from .units import local_datetime

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
SERVICE_STOP_SESSION = "stop_session"
SERVICE_RESET_TOTALS = "reset_totals"
SERVICE_ADD_CHARGE = "add_charge"

SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})
ADD_CHARGE_SCHEMA = SCHEMA.extend(
    {
        vol.Required(ATTR_START): cv.datetime,
        vol.Required(ATTR_COST): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional(ATTR_DURATION): cv.time_period,
        vol.Optional(ATTR_ENERGY_KWH): vol.All(
            vol.Coerce(float), vol.Range(min=0, min_included=False)
        ),
        vol.Optional(ATTR_ODOMETER_KM): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)


def _tracker(hass: HomeAssistant, call: ServiceCall) -> ChargeTracker:
    entry_id = call.data[ATTR_CONFIG_ENTRY_ID]
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_found",
            translation_placeholders={"entry_id": entry_id},
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
            translation_placeholders={"name": entry.title},
        )
    return entry.runtime_data


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    @callback
    def stop_session(call: ServiceCall) -> None:
        _tracker(hass, call).async_force_stop()

    @callback
    def reset_totals(call: ServiceCall) -> None:
        _tracker(hass, call).async_reset_totals()

    async def add_charge(call: ServiceCall) -> ServiceResponse:
        tracker = _tracker(hass, call)
        try:
            session = await tracker.async_add_manual(
                local_datetime(call.data[ATTR_START], dt_util.get_default_time_zone()),
                call.data[ATTR_COST],
                duration=call.data.get(ATTR_DURATION),
                energy_kwh=call.data.get(ATTR_ENERGY_KWH),
                odometer_km=call.data.get(ATTR_ODOMETER_KM),
            )
        except ManualEntryError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=err.code
            ) from err
        return {**session.summary(), "currency": tracker.currency}

    hass.services.async_register(DOMAIN, SERVICE_STOP_SESSION, stop_session, SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD_CHARGE,
        add_charge,
        ADD_CHARGE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_RESET_TOTALS, reset_totals, SCHEMA)
