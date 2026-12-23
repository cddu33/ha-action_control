"""Climate/humidifier end to end: Home Assistant rejects an out-of-range
set_temperature/set_humidity before the entity ever sees it (no clamp, no
state change) -- a rule that expects the raw requested value would fail
every single time. These tests drive the real climate/humidifier
components to confirm the exclusion added in comparator.py matches.
"""
from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.climate import (
    ATTR_TEMPERATURE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.humidifier import HumidifierEntity
from homeassistant.const import UnitOfTemperature

from custom_components.action_control.models import RuleStatus
from tests.conftest import command, make_bench_rule, setup_bench


class SimClimate(ClimateEntity):
    _attr_should_poll = False
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]

    def __init__(self, name: str, *, min_temp: float = 7, max_temp: float = 35) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_min_temp = min_temp
        self._attr_max_temp = max_temp
        self._attr_hvac_mode = HVACMode.HEAT
        self._attr_target_temperature = 20.0

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if ATTR_TEMPERATURE in kwargs:
            self._attr_target_temperature = kwargs[ATTR_TEMPERATURE]
            self.async_write_ha_state()


class SimHumidifier(HumidifierEntity):
    _attr_should_poll = False

    def __init__(self, name: str, *, min_humidity: float = 30, max_humidity: float = 80) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_min_humidity = min_humidity
        self._attr_max_humidity = max_humidity
        self._attr_is_on = True
        self._attr_target_humidity = 50

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()

    async def async_set_humidity(self, humidity: int) -> None:
        self._attr_target_humidity = humidity
        self.async_write_ha_state()


@pytest.mark.parametrize(
    ("make_entity", "service", "attribute", "requested", "reached"),
    [
        (SimClimate, "set_temperature", "temperature", 21, 21),
        # Out of range, Home Assistant rejects the call before the entity
        # sees it: nothing moves, nothing to verify, nothing to retry.
        (SimClimate, "set_temperature", "temperature", 40, 20),
        (SimClimate, "set_temperature", "temperature", 2, 20),
        (SimHumidifier, "set_humidity", "humidity", 55, 55),
        (SimHumidifier, "set_humidity", "humidity", 95, 50),
    ],
)
async def test_a_setpoint_in_or_out_of_range_is_never_falsely_reported(
    hass, make_entity, service, attribute, requested, reached
):
    entity = make_entity("device")
    domain = "climate" if make_entity is SimClimate else "humidifier"
    rule = make_bench_rule(domain, [service], attributes_to_check=[attribute])
    engine, notifications = await setup_bench(hass, [entity], rule)

    await command(hass, entity.entity_id, service, **{attribute: requested})

    assert hass.states.get(entity.entity_id).attributes[attribute] == reached
    assert engine.rule_status[rule.rule_id].status is RuleStatus.OK
    assert notifications == []
