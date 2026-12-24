"""The recovery action: when it runs, how it is verified, who is replayed."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.action_control.models import RuleStatus
from tests.conftest import (
    command,
    make_cover_rule,
    record,
    record_notifications,
    send,
    setup_rule,
)

SALON = "cover.volet_salon"
CUISINE = "cover.volet_cuisine"
GATEWAY = "switch.gateway_restart"


async def _setup(hass: HomeAssistant, **overrides: Any):
    """Covers that never answer. Returns the engine and the open_cover calls."""
    defaults: dict[str, Any] = dict(
        wait_for_change=False,
        check_delay=0,
        retries=0,
        retry_delay=0,
        notify_persistent=False,
    )
    engine = await setup_rule(hass, make_cover_rule(**{**defaults, **overrides}))
    for entity_id in (SALON, CUISINE):
        hass.states.async_set(entity_id, "closed")
    return engine, record(hass, "cover", "open_cover")


def _slow_restart(hass: HomeAssistant) -> list[str]:
    """A recovery action that takes a moment."""
    steps: list[str] = []

    async def _restart(call: ServiceCall) -> None:
        steps.append("started")
        await asyncio.sleep(0.05)
        steps.append("finished")

    hass.services.async_register("script", "restart_gateway", _restart)
    return steps


async def _wait_until(predicate: Callable[[], Any]) -> None:
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0.005)


def _targets(calls: list[ServiceCall]) -> list[str]:
    return sorted(call.data["entity_id"] for call in calls)


# ---- verifying the recovery action ----


@pytest.mark.parametrize(
    ("check_state", "works_on_run", "expected_runs"),
    [
        ("on", 1, 1),
        ("on", 2, 2),
        ("on", None, 3),  # never confirmed: first run + 2 retries
        # Saved before the state became mandatory: a check that could never
        # pass must not re-run the action at all.
        (None, None, 1),
    ],
)
async def test_recovery_action_is_rerun_until_confirmed(
    hass, check_state, works_on_run, expected_runs
):
    """Confirmed or not, the original command is replayed as a last resort."""
    _, opened = await _setup(
        hass,
        retries=2,
        escalation_check_entity_id=GATEWAY,
        escalation_check_state=check_state,
        escalation_check_delay=0,
    )
    hass.states.async_set(GATEWAY, "off")

    def _restart(call: ServiceCall) -> None:
        if len(restarts) == works_on_run:
            hass.states.async_set(GATEWAY, "on")

    restarts = record(hass, "script", "restart_gateway", _restart)

    await command(hass, SALON, "open_cover")

    assert len(restarts) == expected_runs
    assert len(opened) == 4  # the command, 2 retries, the replay


# ---- several entities, one recovery ----


async def test_entities_failing_together_are_all_replayed_after_one_recovery(hass):
    engine, opened = await _setup(
        hass, escalation_replay_delay=0.02, notify_persistent=True
    )
    notifications = record_notifications(hass)
    restarts = _slow_restart(hass)

    await send(hass, [SALON, CUISINE], "open_cover")
    await _wait_until(lambda: restarts)
    opened.clear()
    await hass.async_block_till_done()

    assert restarts == ["started", "finished"]
    assert _targets(opened) == [CUISINE, SALON]
    assert next(iter(engine.rule_status.values())).status is RuleStatus.ESCALATED
    assert not engine.recoveries
    assert len(notifications) == 2
    assert all("recovery action" in call.data["message"] for call in notifications)


async def test_an_entity_failing_during_the_cooldown_is_not_escalated(hass):
    engine, opened = await _setup(hass)
    restarts = record(hass, "script", "restart_gateway")

    await command(hass, SALON, "open_cover")
    opened.clear()
    await command(hass, CUISINE, "open_cover")

    assert len(restarts) == 1
    assert len(opened) == 1  # the command itself, no replay
    assert next(iter(engine.rule_status.values())).status is RuleStatus.FAILED


async def test_a_newer_command_leaves_the_shared_recovery_to_the_other_entity(hass):
    _, opened = await _setup(hass, escalation_replay_delay=0.05)
    record(hass, "cover", "close_cover")
    restarts = _slow_restart(hass)

    await send(hass, [SALON, CUISINE], "open_cover")
    await _wait_until(lambda: restarts)
    opened.clear()
    await command(hass, SALON, "close_cover")

    assert restarts == ["started", "finished"]
    assert _targets(opened) == [CUISINE]


async def test_a_newer_command_stops_the_replay_but_not_the_recovery_action(hass):
    """Stopping the action halfway could leave a gateway switched off."""
    _, opened = await _setup(hass, escalation_replay_delay=30)
    record(hass, "cover", "close_cover")
    restarts = _slow_restart(hass)

    await send(hass, SALON, "open_cover")
    await _wait_until(lambda: restarts)
    await asyncio.wait_for(command(hass, SALON, "close_cover"), 1)

    assert restarts == ["started", "finished"]
    assert len(opened) == 1  # no replay of the cancelled "open"


async def test_unloading_drops_a_recovery_nobody_waits_for_any_more(hass):
    engine, opened = await _setup(hass, escalation_replay_delay=60)
    restarts = _slow_restart(hass)
    await send(hass, SALON, "open_cover")
    await _wait_until(lambda: "finished" in restarts)
    recovery = next(iter(engine.recoveries.values()))

    await engine.async_unload()
    await asyncio.sleep(0)

    assert recovery.task.cancelled()
    assert not engine.recoveries
    assert len(opened) == 1
