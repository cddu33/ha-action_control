"""Covers end to end: movement mode, and commands that overrule a check."""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, callback

from custom_components.action_control.const import DATA_ENGINE, DOMAIN
from custom_components.action_control.models import Rule, RuleStatus
from tests.conftest import make_cover_rule, make_entry

COVER = "cover.volet_salon"


async def _setup(hass: HomeAssistant, **overrides):
    rule: Rule = make_cover_rule(
        **{"escalation_enabled": False, "notify_persistent": False, **overrides}
    )
    entry = make_entry(rule)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    engine = hass.data[DOMAIN][entry.entry_id][DATA_ENGINE]
    return lambda: engine.rule_status[rule.rule_id]


def _register(hass: HomeAssistant, service: str, *outcomes) -> list[ServiceCall]:
    """Register a cover service; the nth call applies the nth (state, position)."""
    calls: list[ServiceCall] = []

    @callback
    def _handle(call: ServiceCall) -> None:
        calls.append(call)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1] if outcomes else None
        if outcome is not None:
            state, position = outcome
            attributes = {} if position is None else {"current_position": position}
            hass.states.async_set(COVER, state, attributes)

    hass.services.async_register("cover", service, _handle)
    return calls


async def _call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call("cover", service, {"entity_id": COVER, **data}, blocking=True)


async def test_a_cover_that_starts_moving_is_ok(hass):
    status = await _setup(hass)
    hass.states.async_set(COVER, "closed", {"current_position": 0})
    calls = _register(hass, "open_cover", ("opening", 5))

    await _call(hass, "open_cover")
    await hass.async_block_till_done()

    assert status().status is RuleStatus.OK
    assert len(calls) == 1


async def test_a_cover_turning_unavailable_is_not_moving(hass):
    status = await _setup(hass)
    hass.states.async_set(COVER, "closed", {"current_position": 0})
    calls = _register(hass, "open_cover", ("unavailable", None))

    await _call(hass, "open_cover")
    await hass.async_block_till_done()

    assert status().status is RuleStatus.FAILED
    assert len(calls) == 2


async def test_a_cover_moving_at_once_on_the_retry_is_seen(hass):
    status = await _setup(hass)
    hass.states.async_set(COVER, "closed", {"current_position": 0})
    calls = _register(hass, "open_cover", None, ("open", 100))

    await _call(hass, "open_cover")
    await hass.async_block_till_done()

    assert status().status is RuleStatus.OK
    assert status().attempt == 1
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("service", "data"), [("stop_cover", {}), ("set_cover_position", {"position": 80})]
)
async def test_a_cover_stopped_or_repositioned_is_not_closed_again(hass, service, data):
    await _setup(
        hass, services=["close_cover"], wait_for_change=False, check_delay=0.05, retry_delay=0
    )
    hass.states.async_set(COVER, "open", {"current_position": 100})
    closes = _register(hass, "close_cover", None)
    _register(hass, service, ("open", 80))

    await _call(hass, "close_cover")
    await _call(hass, service, **data)
    await hass.async_block_till_done()

    assert len(closes) == 1


@pytest.mark.parametrize(
    ("position", "outcome", "expected", "calls"),
    [
        (20, ("closing", 95), RuleStatus.OK, 1),  # starts moving: enough
        (20, None, RuleStatus.FAILED, 2),  # stays put
        (99, None, RuleStatus.OK, 1),  # already there, give or take
    ],
)
async def test_set_position_is_verified_in_movement_mode(hass, position, outcome, expected, calls):
    status = await _setup(hass)
    hass.states.async_set(COVER, "open", {"current_position": 100})
    made = _register(hass, "set_cover_position", outcome)

    await _call(hass, "set_cover_position", position=position)
    await hass.async_block_till_done()

    assert status().status is expected
    assert len(made) == calls


async def test_set_position_without_position_feedback_is_not_a_failure(hass):
    status = await _setup(hass, check_delay=0, retry_delay=0)
    hass.states.async_set(COVER, "open")
    _register(hass, "set_cover_position")

    await _call(hass, "set_cover_position", position=20)
    await hass.async_block_till_done()

    assert status().status is RuleStatus.OK
