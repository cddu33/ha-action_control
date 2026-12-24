"""Tests for the Context-based anti-loop mechanism.

This is the single most important regression test in the suite: it proves
that a service call this integration re-issues (a retry, or a replay after
escalation) never causes its own call_service event to spawn a new watchdog
run for the same or any other rule -- the mechanism that fully replaces the
fragile external guard-switch pattern from the original automations.
"""
from __future__ import annotations

import pytest
from homeassistant.core import Context

from custom_components.action_control.context_registry import SelfIssuedContexts
from tests.conftest import command, make_light_rule, record, setup_rule


def test_self_issued_context_is_recognized():
    registry = SelfIssuedContexts()
    ctx = registry.new_context()
    assert registry.is_self_issued(ctx.id)


def test_unknown_context_is_not_self_issued():
    registry = SelfIssuedContexts()
    assert not registry.is_self_issued(Context().id)
    assert not registry.is_self_issued(None)


def test_context_expires_after_ttl(monkeypatch):
    fake_time = {"now": 0.0}
    monkeypatch.setattr(
        "custom_components.action_control.context_registry.time.monotonic",
        lambda: fake_time["now"],
    )
    registry = SelfIssuedContexts(ttl=10)
    ctx = registry.new_context()  # created at fake time 0, expiry = 10

    fake_time["now"] = 11.0
    assert not registry.is_self_issued(ctx.id)


@pytest.mark.parametrize("self_issued", [True, False])
async def test_only_calls_that_are_not_ours_start_a_run(hass, self_issued):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    hass.states.async_set("light.kitchen", "off")
    record(hass, "light", "turn_on")
    context = engine.contexts.new_context() if self_issued else Context()

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.kitchen"}, context=context
    )
    await hass.async_block_till_done()

    assert bool(engine.rule_status) is not self_issued


def test_held_context_outlives_the_ttl_until_released():
    registry = SelfIssuedContexts(ttl=0)
    with registry.hold() as ctx:
        assert registry.is_self_issued(ctx.id)
    assert not registry.is_self_issued(ctx.id)

    registry = SelfIssuedContexts(ttl=60)
    with registry.hold() as ctx:
        pass
    assert registry.is_self_issued(ctx.id)


async def test_recovery_action_longer_than_the_ttl_is_not_watched(hass):
    rule = make_light_rule(
        domains=["light", "switch"],
        services=[],
        retries=0,
        notify_persistent=False,
        escalation_enabled=True,
        escalation_replay_delay=0,
        escalation_action=[
            {"delay": {"milliseconds": 100}},
            {"action": "switch.turn_on", "target": {"entity_id": "switch.gateway"}},
        ],
    )
    engine = await setup_rule(hass, rule)
    engine.contexts._ttl = 0.02
    hass.states.async_set("light.a", "off")
    hass.states.async_set("switch.gateway", "off")
    gateway_calls = record(hass, "switch", "turn_on")
    record(hass, "light", "turn_on")

    await command(hass, "light.a", "turn_on")

    assert len(gateway_calls) == 1
    assert engine.rule_status[rule.rule_id].entity_id == "light.a"
    assert (rule.rule_id, "switch.gateway") not in engine._run_tokens
