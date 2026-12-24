"""The newest command wins: what becomes of the check it overrules."""
from __future__ import annotations

import asyncio

import pytest
from homeassistant.setup import async_setup_component

from custom_components.action_control import watchdog
from custom_components.action_control.models import Rule, RuleStatus
from tests.conftest import (
    command,
    make_light_rule,
    record,
    record_notifications,
    send,
    setup_rule,
)

LIGHT = "light.kitchen"


@pytest.mark.parametrize("lock_held", [False, True])
async def test_a_superseded_run_is_dropped_without_waiting_for_the_lock(hass, lock_held):
    """The lock is held for a whole run, sleeps included. An already-obsolete
    check must bail out instead of queueing behind it."""
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    calls = record(hass, "light", "turn_on")
    engine.next_run_token(rule.rule_id, LIGHT)
    lock = engine.lock_for(rule.rule_id, LIGHT)
    if lock_held:
        await lock.acquire()

    await asyncio.wait_for(
        watchdog.async_run_watchdog(
            engine, rule, LIGHT, "light", "turn_on", {}, frozenset({"on"}), {}, run_token=0
        ),
        timeout=1,
    )

    assert calls == []
    assert engine.rule_status == {}


async def test_a_run_superseded_during_the_check_reports_nothing(hass):
    """An opposite command landing mid-check must not be reported as a
    failure: the entity is where the newer command asked it to be."""
    # retries=0, so the retry loop body never runs and the check goes straight
    # from the comparison to the failure path.
    rule = make_light_rule(retries=0, check_delay=0.05)
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    record(hass, "light", "turn_on")
    notifications = record_notifications(hass)

    await send(hass, LIGHT, "turn_on")
    engine.next_run_token(rule.rule_id, LIGHT)
    await hass.async_block_till_done()

    assert notifications == []
    assert engine.rule_status == {}


async def test_a_newer_command_cancels_the_check_in_progress(hass):
    """Turn on, then off a few seconds later: the "on" check is dropped on
    the spot, and the "off" one is verified without queueing behind it."""
    rule = make_light_rule(check_delay=30)
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    # Never applies: left alone, the "on" check would sleep, then retry.
    turn_on_calls = record(hass, "light", "turn_on")
    record(hass, "light", "turn_off")

    await send(hass, LIGHT, "turn_on")
    # Would take the full 30 s check_delay if the "on" check still held the lock.
    await asyncio.wait_for(command(hass, LIGHT, "turn_off"), 1)

    assert len(turn_on_calls) == 1  # the user's own call, never retried
    status = engine.rule_status[rule.rule_id]
    assert status.status is RuleStatus.OK
    assert status.expected_state == "off"


@pytest.mark.parametrize("domain", ["light", "homeassistant"])
async def test_a_command_the_rule_does_not_watch_still_cancels_its_check(hass, domain):
    """A rule watching only turn_on must drop its check when the light is
    turned off -- and above all not retry, switching it back on.
    homeassistant.turn_off reaches the light as a light.turn_off of its own."""
    assert await async_setup_component(hass, "homeassistant", {})
    engine = await setup_rule(hass, make_light_rule(services=["turn_on"], check_delay=0.05))
    hass.states.async_set(LIGHT, "off")
    turn_on_calls = record(hass, "light", "turn_on")
    record(hass, "light", "turn_off", lambda call: hass.states.async_set(LIGHT, "off"))
    notifications = record_notifications(hass)

    await send(hass, LIGHT, "turn_on")
    await hass.services.async_call(domain, "turn_off", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()

    assert len(turn_on_calls) == 1
    assert notifications == []
    assert engine._runs == {}  # noqa: SLF001


async def test_a_second_adjustment_replaces_the_check_of_the_first(hass):
    """set_temperature implies no state, so it does not cancel the checks of
    other rules -- but it does replace this rule's own."""
    rule = Rule(
        domains=["climate"], attributes_to_check=["temperature"], check_delay=30, retries=0
    )
    engine = await setup_rule(hass, rule)
    hass.states.async_set("climate.salon", "heat", {"temperature": 18})
    record(hass, "climate", "set_temperature")

    await send(hass, "climate.salon", "set_temperature", temperature=21)
    # Back to what it already is: over at once, unless the first check, still
    # asleep for 30 s, holds the lock.
    await asyncio.wait_for(command(hass, "climate.salon", "set_temperature", temperature=18), 1)

    status = engine.rule_status[rule.rule_id]
    assert status.status is RuleStatus.OK
    assert status.expected_attributes == {"temperature": 18}
