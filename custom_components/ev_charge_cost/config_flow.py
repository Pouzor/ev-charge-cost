"""Config and options flows for EV Charge Cost."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_NAME,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_COST,
    ATTR_DURATION,
    ATTR_ENERGY_KWH,
    ATTR_ODOMETER_KM,
    ATTR_START,
    CONF_CONNECTED_ENTITY,
    CONF_ENERGY_ENTITY,
    CONF_MIN_ENERGY_KWH,
    CONF_ODOMETER_ENTITY,
    CONF_POWER_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_FIXED,
    CONF_PRICE_MODE,
    CONF_START_DELAY_S,
    CONF_STOP_DELAY_S,
    CONF_THRESHOLD_W,
    DEFAULT_MIN_ENERGY_KWH,
    DEFAULT_NAME,
    DEFAULT_START_DELAY_S,
    DEFAULT_STOP_DELAY_S,
    DEFAULT_THRESHOLD_W,
    DOMAIN,
    PRICE_MODE_ENTITY,
    PRICE_MODE_FIXED,
)
from .session import ManualEntryError
from .units import currency_symbol, local_datetime, price_per_kwh


def _number(
    minimum: float, maximum: float, step: float | str, unit: str
) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=step,
            unit_of_measurement=unit,
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _sources_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_POWER_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="power")
            ),
            vol.Optional(CONF_CONNECTED_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="binary_sensor")
            ),
            vol.Optional(CONF_ENERGY_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="energy")
            ),
            vol.Optional(CONF_ODOMETER_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="distance")
            ),
        }
    )


DETECTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_THRESHOLD_W, default=DEFAULT_THRESHOLD_W): _number(
            1, 50000, 1, UnitOfPower.WATT
        ),
        vol.Required(CONF_START_DELAY_S, default=DEFAULT_START_DELAY_S): _number(
            0, 3600, 1, UnitOfTime.SECONDS
        ),
        vol.Required(CONF_STOP_DELAY_S, default=DEFAULT_STOP_DELAY_S): _number(
            0, 3600, 1, UnitOfTime.SECONDS
        ),
        vol.Required(CONF_MIN_ENERGY_KWH, default=DEFAULT_MIN_ENERGY_KWH): _number(
            0, 100, 0.01, UnitOfEnergy.KILO_WATT_HOUR
        ),
    }
)

PRICE_MODE_SCHEMA = vol.Schema(
    {
        vol.Required(
            CONF_PRICE_MODE, default=PRICE_MODE_FIXED
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[PRICE_MODE_FIXED, PRICE_MODE_ENTITY],
                translation_key=CONF_PRICE_MODE,
                mode=selector.SelectSelectorMode.LIST,
            )
        ),
    }
)


def _price_fixed_schema(hass: HomeAssistant) -> vol.Schema:
    unit = f"{currency_symbol(hass.config.currency)}/{UnitOfEnergy.KILO_WATT_HOUR}"
    return vol.Schema({vol.Required(CONF_PRICE_FIXED): _number(0, 1000, "any", unit)})


def _placeholders(hass: HomeAssistant) -> dict[str, str]:
    return {"currency": currency_symbol(hass.config.currency)}


PRICE_ENTITY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PRICE_ENTITY): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["sensor", "input_number", "number"])
        ),
    }
)


def _validate_price_entity(hass: HomeAssistant, entity_id: str) -> dict[str, str]:
    """Reject a price entity whose unit cannot be converted to <currency>/kWh."""
    state = hass.states.get(entity_id)
    if state is None:
        return {}
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if price_per_kwh(1.0, unit, hass.config.currency) is None:
        return {CONF_PRICE_ENTITY: "unsupported_price_unit"}
    return {}


class EvChargeCostConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create a charge point: sources → detection → price."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EvChargeCostOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_POWER_ENTITY])
            self._abort_if_unique_id_configured()
            self._data.update(user_input)
            return await self.async_step_detection()

        schema = vol.Schema(
            {vol.Required(CONF_NAME, default=DEFAULT_NAME): selector.TextSelector()}
        ).extend(_sources_schema().schema)
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_detection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_price()
        return self.async_show_form(step_id="detection", data_schema=DETECTION_SCHEMA)

    async def async_step_price(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            if user_input[CONF_PRICE_MODE] == PRICE_MODE_ENTITY:
                return await self.async_step_price_entity()
            return await self.async_step_price_fixed()
        return self.async_show_form(step_id="price", data_schema=PRICE_MODE_SCHEMA)

    async def async_step_price_fixed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return self._create()
        return self.async_show_form(
            step_id="price_fixed",
            data_schema=_price_fixed_schema(self.hass),
            description_placeholders=_placeholders(self.hass),
        )

    async def async_step_price_entity(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_price_entity(self.hass, user_input[CONF_PRICE_ENTITY])
            if not errors:
                self._data.update(user_input)
                return self._create()
        return self.async_show_form(
            step_id="price_entity",
            data_schema=PRICE_ENTITY_SCHEMA,
            errors=errors,
            description_placeholders=_placeholders(self.hass),
        )

    def _create(self) -> ConfigFlowResult:
        return self.async_create_entry(title=self._data[CONF_NAME], data=self._data)


class EvChargeCostOptionsFlow(OptionsFlow):
    """Edit every setting of an existing charge point."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    @property
    def _current(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "manual_charge"]
        )

    async def async_step_manual_charge(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Record a charge done elsewhere, without touching the options."""
        tracker = getattr(self.config_entry, "runtime_data", None)
        if tracker is None:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            duration = user_input.get(ATTR_DURATION)
            try:
                session = await tracker.async_add_manual(
                    local_datetime(
                        dt_util.parse_datetime(user_input[ATTR_START]),
                        dt_util.get_default_time_zone(),
                    ),
                    float(user_input[ATTR_COST]),
                    duration=cv.time_period(duration) if duration else None,
                    energy_kwh=user_input.get(ATTR_ENERGY_KWH),
                    odometer_km=user_input.get(ATTR_ODOMETER_KM),
                )
            except ManualEntryError as err:
                errors["base"] = err.code
            else:
                return self.async_abort(
                    reason="charge_added",
                    description_placeholders={
                        "energy": f"{session.energy_kwh:.2f}",
                        "cost": f"{session.cost:.2f}",
                        "currency": currency_symbol(self.hass.config.currency),
                        "distance": (
                            f"{session.distance_km:.0f}"
                            if session.distance_km is not None
                            else "?"
                        ),
                    },
                )
        schema = vol.Schema(
            {
                vol.Required(ATTR_START): selector.DateTimeSelector(),
                vol.Required(ATTR_COST): _number(
                    0, 10000, 0.01, currency_symbol(self.hass.config.currency)
                ),
                vol.Optional(ATTR_DURATION): selector.DurationSelector(),
                vol.Optional(ATTR_ENERGY_KWH): _number(
                    0.01, 1000, 0.01, UnitOfEnergy.KILO_WATT_HOUR
                ),
                vol.Optional(ATTR_ODOMETER_KM): _number(0, 10000000, 1, "km"),
            }
        )
        return self.async_show_form(
            step_id="manual_charge",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._options.update(user_input)
            # Store the keys explicitly so clearing a field overrides entry.data.
            for key in (
                CONF_CONNECTED_ENTITY,
                CONF_ENERGY_ENTITY,
                CONF_ODOMETER_ENTITY,
            ):
                self._options[key] = user_input.get(key)
            return await self.async_step_price()

        schema = _sources_schema().extend(DETECTION_SCHEMA.schema)
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(schema, self._current),
        )

    async def async_step_price(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._options.update(user_input)
            if user_input[CONF_PRICE_MODE] == PRICE_MODE_ENTITY:
                return await self.async_step_price_entity()
            return await self.async_step_price_fixed()
        return self.async_show_form(
            step_id="price",
            data_schema=self.add_suggested_values_to_schema(
                PRICE_MODE_SCHEMA, self._current
            ),
        )

    async def async_step_price_fixed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._options.update(user_input)
            return self.async_create_entry(data=self._options)
        return self.async_show_form(
            step_id="price_fixed",
            data_schema=self.add_suggested_values_to_schema(
                _price_fixed_schema(self.hass), self._current
            ),
            description_placeholders=_placeholders(self.hass),
        )

    async def async_step_price_entity(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_price_entity(self.hass, user_input[CONF_PRICE_ENTITY])
            if not errors:
                self._options.update(user_input)
                return self.async_create_entry(data=self._options)
        return self.async_show_form(
            step_id="price_entity",
            data_schema=self.add_suggested_values_to_schema(
                PRICE_ENTITY_SCHEMA, self._current
            ),
            errors=errors,
            description_placeholders=_placeholders(self.hass),
        )
