"""Tests for the per-rule status sensor."""
from __future__ import annotations

from tests.conftest import command, make_light_rule, record, rule_sensor, setup_rule


async def test_sensor_follows_the_rule_status(hass):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    entity_id = rule_sensor(hass, engine, rule)

    state = hass.states.get(entity_id)
    assert state.state == "idle"
    assert set(state.attributes["options"]) == {
        "idle",
        "ok",
        "retrying",
        "escalated",
        "failed",
    }

    hass.states.async_set("light.kitchen", "off")

    record(
        hass,
        "light",
        "turn_on",
        lambda call: hass.states.async_set("light.kitchen", "on", {"brightness": 200}),
    )

    await command(hass, "light.kitchen", "turn_on", brightness=200)

    state = hass.states.get(entity_id)
    assert state.state == "ok"
    assert state.attributes["entity_id"] == "light.kitchen"
    assert state.attributes["expected_state"] == "on"
    assert isinstance(state.attributes["response_duration"], float)
    assert state.attributes["response_duration"] >= 0
    # Surfaced so the info-log toggle is verifiable without diagnostics.
    assert state.attributes["log_entity_info"] is False
    assert state.attributes["notify_retry"] is False
    assert state.attributes["retry_count"] == 0
    assert state.attributes["retry_counts"] == {}
