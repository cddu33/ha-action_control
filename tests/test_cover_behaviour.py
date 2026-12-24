"""Covers end to end: movement mode, and commands that overrule a check."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.action_control.models import RuleRunStatus, RuleStatus
from tests.conftest import command, make_cover_rule, record, send, setup_rule

COVER = "cover.volet_salon"


async def _setup(hass: HomeAssistant, **overrides: Any) -> Callable[[], RuleRunStatus]:
    """Returns a getter for the rule's status."""
    rule = make_cover_rule(
        **{"escalation_enabled": False, "notify_persistent": False, **overrides}
    )
    engine = await setup_rule(hass, rule)
    return lambda: engine.rule_status[rule.rule_id]


def _register(
    hass: HomeAssistant, service: str, *outcomes: tuple[str, int | None] | None
) -> list[ServiceCall]:
    """A cover service whose nth call leads to the nth (state, position)."""

    def _apply(call: ServiceCall) -> None:
        if len(calls) <= len(outcomes) and (outcome := outcomes[len(calls) - 1]):
            _set_cover(hass, *outcome)

    calls = record(hass, "cover", service, _apply)
    return calls


def _set_cover(hass: HomeAssistant, state: str, position: int | None = None) -> None:
    attributes = {} if position is None else {"current_position": position}
    hass.states.async_set(COVER, state, attributes)


# ---- movement mode ----


@pytest.mark.parametrize(
    ("outcomes", "expected", "calls"),
    [
        ([("opening", 5)], RuleStatus.OK, 1),
        ([None, ("open", 100)], RuleStatus.OK, 2),  # moves at once, on the retry
        # Losing the attribute is not a movement.
        ([("unavailable", None)], RuleStatus.FAILED, 2),
        # Says "open" but never moves: the state alone does not count.
        ([("open", 0)], RuleStatus.FAILED, 2),
    ],
)
async def test_open_cover_in_movement_mode(hass, outcomes, expected, calls):
    status = await _setup(hass)
    _set_cover(hass, "closed", 0)
    made = _register(hass, "open_cover", *outcomes)

    await command(hass, COVER, "open_cover")

    assert status().status is expected
    assert len(made) == calls


@pytest.mark.parametrize(
    ("outcome", "expected"), [(("open", None), RuleStatus.OK), (None, RuleStatus.FAILED)]
)
async def test_a_cover_without_position_feedback_is_checked_on_its_state(
    hass, outcome, expected
):
    """It must not time out waiting for an attribute that never changes."""
    status = await _setup(hass, retries=0, check_delay=0.01, change_timeout=30)
    _set_cover(hass, "closed")
    _register(hass, "open_cover", outcome)

    await asyncio.wait_for(command(hass, COVER, "open_cover"), 1)

    assert status().status is expected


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
    _set_cover(hass, "open", 100)
    made = _register(hass, "set_cover_position", outcome)

    await command(hass, COVER, "set_cover_position", position=position)

    assert status().status is expected
    assert len(made) == calls


async def test_set_position_without_position_feedback_is_not_a_failure(hass):
    status = await _setup(hass, check_delay=0, retry_delay=0)
    _set_cover(hass, "open")
    _register(hass, "set_cover_position")

    await command(hass, COVER, "set_cover_position", position=20)

    assert status().status is RuleStatus.OK


# ---- overruled by hand ----


@pytest.mark.parametrize(
    ("service", "data"), [("stop_cover", {}), ("set_cover_position", {"position": 80})]
)
async def test_a_cover_stopped_or_repositioned_is_not_closed_again(hass, service, data):
    await _setup(
        hass, services=["close_cover"], wait_for_change=False, check_delay=0.05, retry_delay=0
    )
    _set_cover(hass, "open", 100)
    closes = _register(hass, "close_cover", None)
    _register(hass, service, ("open", 80))

    await send(hass, COVER, "close_cover")
    await command(hass, COVER, service, **data)

    assert len(closes) == 1
