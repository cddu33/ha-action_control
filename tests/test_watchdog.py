"""One run from the call to its outcome: verify, retry, notify, log."""
from __future__ import annotations

import logging

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.action_control import watchdog
from custom_components.action_control.const import (
    DOMAIN,
    MAX_RETRY_DELAY,
    RETRY_BACKOFF_CONSTANT,
    RETRY_BACKOFF_EXPONENTIAL,
    RETRY_BACKOFF_LINEAR,
)
from custom_components.action_control.models import Rule, RuleStatus
from tests.conftest import command, make_light_rule, record, record_notifications, setup_rule

LIGHT = "light.kitchen"
LOGGER = "custom_components.action_control.watchdog"


def _turned_on(hass: HomeAssistant, *, after: int = 1) -> list[ServiceCall]:
    """light.turn_on, only taking effect from the nth call on."""

    def _apply(call: ServiceCall) -> None:
        if len(calls) >= after:
            hass.states.async_set(LIGHT, "on", {"brightness": call.data.get("brightness")})

    calls = record(hass, "light", "turn_on", _apply)
    return calls


# ---- outcomes ----


@pytest.mark.parametrize("backoff", [RETRY_BACKOFF_CONSTANT, RETRY_BACKOFF_EXPONENTIAL])
async def test_a_command_never_applied_is_retried_then_notified(hass, backoff):
    rule = make_light_rule(retries=3, retry_delay=0.001, retry_backoff=backoff)
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    calls = record(hass, "light", "turn_on")
    notifications = record_notifications(hass)

    await command(hass, LIGHT, "turn_on", brightness=200)

    assert len(calls) == 4  # the command itself, then 3 retries
    assert len(notifications) == 1
    assert LIGHT in notifications[0].data["message"]
    assert engine.rule_status[rule.rule_id].status is RuleStatus.FAILED


@pytest.mark.parametrize(
    ("applied_by_call", "logged", "not_logged"),
    [
        # Settling during the plain check_delay wait is not a retry: logged
        # as one, it would overcount them for anyone grepping the log.
        (1, "no retry needed", "verified OK after retry"),
        (2, "verified OK after retry", "no retry needed"),
    ],
)
async def test_a_command_that_ends_up_applied_is_ok(
    hass, caplog, applied_by_call, logged, not_logged
):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    calls = _turned_on(hass, after=applied_by_call)
    notifications = record_notifications(hass)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await command(hass, LIGHT, "turn_on", brightness=200)

    assert len(calls) == applied_by_call
    assert notifications == []
    assert engine.rule_status[rule.rule_id].status is RuleStatus.OK
    assert logged in caplog.text
    assert not_logged not in caplog.text


async def test_already_satisfied_command_exits_immediately_without_retry(hass):
    rule = make_light_rule(check_delay=30)
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "on", {"brightness": 200})
    calls = record(hass, "light", "turn_on")

    await command(hass, LIGHT, "turn_on", brightness=200)

    assert len(calls) == 1
    status = engine.rule_status[rule.rule_id]
    assert status.status is RuleStatus.OK
    assert 0 <= status.response_duration < 1


async def test_scene_activation_resolves_immediately_without_retry(hass):
    """Nothing meaningful to compare: a scene's state is a timestamp."""
    rule = Rule(name="Scenes", domains=["scene"], services=["turn_on"], check_delay=30)
    engine = await setup_rule(hass, rule)
    hass.states.async_set("scene.movie_night", "2024-01-01T00:00:00+00:00")
    calls = record(hass, "scene", "turn_on")

    await command(hass, "scene.movie_night", "turn_on")

    assert len(calls) == 1
    assert engine.rule_status[rule.rule_id].status is RuleStatus.OK


async def test_global_switch_off_watches_nothing(hass):
    engine = await setup_rule(hass, make_light_rule(), enabled=False)
    hass.states.async_set(LIGHT, "off")
    calls = record(hass, "light", "turn_on")

    await command(hass, LIGHT, "turn_on", brightness=200)

    assert len(calls) == 1
    assert engine.rule_status == {}


async def test_a_light_transition_is_waited_for_before_checking(hass):
    """Checked mid-fade, a light looks wrong, and the retry restarts the fade."""
    await setup_rule(hass, make_light_rule(check_delay=0, retries=1))
    hass.states.async_set(LIGHT, "off")
    calls = record(
        hass,
        "light",
        "turn_on",
        lambda call: hass.loop.call_later(
            0.1, hass.states.async_set, LIGHT, "on", {"brightness": 200}
        ),
    )

    await command(hass, LIGHT, "turn_on", brightness=200, transition=0.2)

    assert len(calls) == 1  # never re-issued


async def test_turning_a_light_on_at_brightness_zero_expects_it_off(hass):
    await setup_rule(hass, make_light_rule())
    hass.states.async_set(LIGHT, "on", {"brightness": 200})
    record(hass, "light", "turn_on", lambda call: hass.states.async_set(LIGHT, "off"))
    notifications = record_notifications(hass)

    await command(hass, LIGHT, "turn_on", brightness=0)

    assert notifications == []


# ---- services that raise ----


def _boom(call: ServiceCall) -> None:
    raise RuntimeError("device offline")


async def test_a_failing_command_still_reports(hass):
    """A service call that raises must not kill the run silently."""
    await setup_rule(hass, make_light_rule())
    hass.states.async_set(LIGHT, "off")
    record(hass, "light", "turn_on", _boom)
    notifications = record_notifications(hass)

    await command(hass, LIGHT, "turn_on", brightness=200)

    assert len(notifications) == 1


async def test_a_failing_notification_does_not_skip_the_notify_service(hass):
    rule = make_light_rule(notify_service="mobile")
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    record(hass, "light", "turn_on")
    record(hass, "persistent_notification", "create", _boom)
    notified = record(hass, "notify", "mobile")

    await command(hass, LIGHT, "turn_on", brightness=200)

    assert len(notified) == 1
    assert engine.rule_status[rule.rule_id].status is RuleStatus.FAILED


# ---- how a retry is issued ----


def test_a_toggle_is_replayed_as_the_service_it_stood_for():
    replay = watchdog._reissued_call  # noqa: SLF001

    assert replay("light", "toggle", {"brightness": 200}, frozenset({"on"})) == (
        "turn_on",
        {"brightness": 200},
    )
    # turn_off rejects brightness: only a transition is carried over.
    assert replay(
        "light", "toggle", {"brightness": 200, "transition": 2}, frozenset({"off"})
    ) == ("turn_off", {"transition": 2})
    assert replay("cover", "toggle", {}, frozenset({"open", "opening"})) == ("open_cover", {})
    assert replay("valve", "toggle", {}, frozenset({"closed", "closing"})) == (
        "close_valve",
        {},
    )
    # Relative steps and flashes are never replayed; targets are dropped.
    assert replay(
        "light",
        "turn_on",
        {"entity_id": "light.x", "brightness_step_pct": 10, "flash": "short"},
        frozenset({"on"}),
    ) == ("turn_on", {})


@pytest.mark.parametrize(
    ("backoff", "base", "attempt", "delay"),
    [
        (RETRY_BACKOFF_CONSTANT, 5, 1, 5),
        (RETRY_BACKOFF_CONSTANT, 5, 5, 5),
        (RETRY_BACKOFF_LINEAR, 2, 1, 2),
        (RETRY_BACKOFF_LINEAR, 2, 3, 6),
        (RETRY_BACKOFF_EXPONENTIAL, 1, 1, 1),
        (RETRY_BACKOFF_EXPONENTIAL, 1, 4, 8),
        (RETRY_BACKOFF_EXPONENTIAL, 1000, 10, MAX_RETRY_DELAY),  # capped
    ],
)
def test_compute_retry_delay(backoff, base, attempt, delay):
    assert watchdog._compute_retry_delay(base, backoff, attempt) == delay  # noqa: SLF001


# ---- per-rule info log, retry count and notification ----


@pytest.mark.parametrize("enabled", [True, False])
async def test_info_summary_is_logged_only_when_enabled(hass, caplog, enabled):
    await setup_rule(hass, make_light_rule(log_entity_info=enabled))
    hass.states.async_set(LIGHT, "on", {"brightness": 200})
    record(hass, "light", "turn_on")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await command(hass, LIGHT, "turn_on", brightness=200)

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and record.levelno == logging.INFO
    ]
    if enabled:
        assert len(messages) == 1
        assert f"{LIGHT} -> ok" in messages[0]
    else:
        assert messages == []


async def test_notify_retry_updates_one_notification_with_the_running_count(hass):
    rule = make_light_rule(notify_retry=True)
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    record(hass, "light", "turn_on")
    notifications = record_notifications(hass)

    await command(hass, LIGHT, "turn_on", brightness=200)

    retry_id = f"{DOMAIN}_{rule.rule_id}_{LIGHT}_retry"
    retries = [
        call.data["message"]
        for call in notifications
        if call.data["notification_id"] == retry_id
    ]
    assert len(retries) == 2
    assert "1/2" in retries[0]
    assert "2/2" in retries[1]
    assert "2" in retries[1].splitlines()[-1]
    assert engine.retry_counts[rule.rule_id] == {LIGHT: 2}

    # A second failing command keeps counting from where the first stopped.
    await command(hass, LIGHT, "turn_on", brightness=200)
    assert engine.retry_counts[rule.rule_id] == {LIGHT: 4}


async def test_retries_are_counted_but_not_notified_by_default(hass):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    record(hass, "light", "turn_on")
    notifications = record_notifications(hass)

    await command(hass, LIGHT, "turn_on", brightness=200)

    assert not any(call.data["notification_id"].endswith("_retry") for call in notifications)
    assert engine.retry_counts[rule.rule_id] == {LIGHT: 2}
