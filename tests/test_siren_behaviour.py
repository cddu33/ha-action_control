"""Sirens end to end: a `duration` makes a siren auto-revert to off on its
own, exactly like a light's `flash` -- nothing to verify, and nothing to
replay.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.components.siren import SirenEntity, SirenEntityFeature

from custom_components.action_control.models import Rule, RuleStatus
from tests.conftest import command, make_bench_rule, setup_bench


class SimSiren(SirenEntity):
    _attr_should_poll = False
    _attr_supported_features = (
        SirenEntityFeature.TURN_ON
        | SirenEntityFeature.TURN_OFF
        | SirenEntityFeature.DURATION
        | SirenEntityFeature.TONES
        | SirenEntityFeature.VOLUME_SET
    )
    _attr_available_tones = ["alarm", "chime"]

    def __init__(self, name: str) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_is_on = False
        self.received: list[tuple[str, dict[str, Any]]] = []
        self._revert_handle: asyncio.TimerHandle | None = None

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.received.append(("on", kwargs))
        self._attr_is_on = True
        self.async_write_ha_state()
        duration = kwargs.get("duration")
        if duration:
            self._revert_handle = self.hass.loop.call_later(duration, self._auto_off)

    def _auto_off(self) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()

    def simulate_auto_revert_now(self) -> None:
        """Fire the auto-revert immediately instead of waiting out `duration`."""
        if self._revert_handle is not None:
            self._revert_handle.cancel()
            self._revert_handle = None
        self._auto_off()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.received.append(("off", kwargs))
        self._attr_is_on = False
        self.async_write_ha_state()


def _siren_rule() -> Rule:
    return make_bench_rule("siren", ["turn_on", "turn_off", "toggle"])


@pytest.mark.parametrize(
    "commands",
    [
        [("turn_on", {"tone": "alarm"})],
        [("toggle", {})],  # its schema carries no extra data, not even duration
        [("turn_on", {}), ("turn_off", {})],
    ],
)
async def test_without_a_duration_a_siren_is_verified_normally(hass, commands):
    siren = SimSiren("alarm")
    rule = _siren_rule()
    engine, notifications = await setup_bench(hass, [siren], rule)

    for service, data in commands:
        await command(hass, siren.entity_id, service, **data)

    assert engine.rule_status[rule.rule_id].status is RuleStatus.OK
    assert notifications == []


async def test_turn_on_with_duration_is_never_reported_even_after_auto_revert(hass):
    siren = SimSiren("alarm")
    rule = _siren_rule()
    engine, notifications = await setup_bench(hass, [siren], rule)

    await command(hass, siren.entity_id, "turn_on", duration=1)
    siren.simulate_auto_revert_now()  # the hardware reverting on its own
    await hass.async_block_till_done()

    assert hass.states.get(siren.entity_id).state == "off"
    assert engine.rule_status[rule.rule_id].status is RuleStatus.OK
    assert notifications == []
    assert len(siren.received) == 1  # nothing replayed
