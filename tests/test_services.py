"""Tests for the services: run_rule and the two resets."""
from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.action_control.const import DOMAIN
from custom_components.action_control.models import RuleStatus
from tests.conftest import make_light_rule, record, rule_sensor, setup_rule

LIGHT = "light.kitchen"


async def _call(hass: HomeAssistant, service: str, sensor: str, **data: Any) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"rule_sensor": sensor, **data}, blocking=True
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("service_data", "service", "passed_on"),
    [
        ({"brightness": 150}, "turn_on", {"brightness": 150}),  # the rule's first one
        ({"service": "toggle"}, "toggle", {}),
    ],
)
async def test_run_rule_issues_the_call_and_verifies_it(hass, service_data, service, passed_on):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    hass.states.async_set(LIGHT, "off")
    calls = record(
        hass, "light", service, lambda call: hass.states.async_set(LIGHT, "on", passed_on)
    )

    await _call(
        hass,
        "run_rule",
        rule_sensor(hass, engine, rule),
        entity_id=LIGHT,
        service_data=service_data,
    )

    assert [dict(call.data) for call in calls] == [{"entity_id": LIGHT, **passed_on}]
    assert engine.rule_status[rule.rule_id].status is RuleStatus.OK


@pytest.mark.parametrize(
    ("services", "sensor", "entity_id", "message"),
    [
        (["turn_on"], None, "switch.garage", "domains"),
        (["turn_on"], "sensor.not_a_rule", LIGHT, "not an Action Control rule sensor"),
        ([], None, LIGHT, "no configured service"),
    ],
)
async def test_run_rule_rejects_what_it_cannot_run(hass, services, sensor, entity_id, message):
    rule = make_light_rule(services=services)
    engine = await setup_rule(hass, rule)

    with pytest.raises(ServiceValidationError, match=message):
        await _call(
            hass, "run_rule", sensor or rule_sensor(hass, engine, rule), entity_id=entity_id
        )


async def test_resets(hass):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    sensor = rule_sensor(hass, engine, rule)
    engine.arm_escalation_cooldown(rule.rule_id, 300)
    engine.count_retry(rule.rule_id, LIGHT)
    await hass.async_block_till_done()
    assert hass.states.get(sensor).attributes["retry_count"] == 1

    await _call(hass, "reset_escalation_cooldown", sensor)
    assert engine.escalation_ready(rule.rule_id)
    assert engine.retry_counts  # one reset leaves the other alone

    await _call(hass, "reset_retry_count", sensor)
    assert engine.retry_counts == {}
    assert hass.states.get(sensor).attributes["retry_count"] == 0
