"""Vacuums end to end: start/pause/stop/return_to_base/clean_spot now have a
modeled expected state (previously a silent no-op -- any rule on `vacuum`
could never detect a real failure).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)

from custom_components.action_control.models import Rule, RuleStatus
from tests.conftest import command, make_bench_rule, setup_bench


class SimVacuum(StateVacuumEntity):
    _attr_should_poll = False
    _attr_supported_features = (
        VacuumEntityFeature.START
        | VacuumEntityFeature.PAUSE
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
        | VacuumEntityFeature.CLEAN_SPOT
    )

    def __init__(self, name: str, *, obeys: bool = True) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_activity = VacuumActivity.DOCKED
        self.obeys = obeys

    async def async_start(self) -> None:
        if self.obeys:
            self._attr_activity = VacuumActivity.CLEANING
            self.async_write_ha_state()

    async def async_pause(self) -> None:
        if self.obeys:
            self._attr_activity = VacuumActivity.PAUSED
            self.async_write_ha_state()

    async def async_stop(self, **kwargs: Any) -> None:
        if self.obeys:
            self._attr_activity = VacuumActivity.IDLE
            self.async_write_ha_state()

    async def async_return_to_base(self, **kwargs: Any) -> None:
        if self.obeys:
            self._attr_activity = VacuumActivity.RETURNING
            self.async_write_ha_state()

    async def async_clean_spot(self, **kwargs: Any) -> None:
        if self.obeys:
            self._attr_activity = VacuumActivity.CLEANING
            self.async_write_ha_state()


def _vacuum_rule() -> Rule:
    return make_bench_rule(
        "vacuum", ["start", "pause", "stop", "return_to_base", "clean_spot"]
    )


async def test_an_obedient_vacuum_is_never_falsely_reported(hass):
    vacuum = SimVacuum("roomba")
    rule = _vacuum_rule()
    engine, notifications = await setup_bench(hass, [vacuum], rule)

    for service in ("start", "pause", "stop", "return_to_base", "clean_spot"):
        engine.rule_status.clear()
        await command(hass, vacuum.entity_id, service)
        assert engine.rule_status[rule.rule_id].status is RuleStatus.OK, service

    assert notifications == []


async def test_a_vacuum_that_ignores_start_is_reported(hass):
    vacuum = SimVacuum("stuck", obeys=False)
    rule = _vacuum_rule()
    engine, notifications = await setup_bench(hass, [vacuum], rule)

    await command(hass, vacuum.entity_id, "start")

    assert engine.rule_status[rule.rule_id].status is RuleStatus.FAILED
    assert len(notifications) == 1
