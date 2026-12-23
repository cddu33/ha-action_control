"""Tests for what the engine persists, and the repair issues it raises."""
from __future__ import annotations

import pytest
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import issue_registry as ir

from custom_components.action_control.const import DATA_ENGINE, DOMAIN, OPT_RULES
from custom_components.action_control.coordinator import ActionControlEngine
from tests.conftest import make_entry, make_light_rule, setup_rule


async def _reload(hass, engine: ActionControlEngine, options=None) -> ActionControlEngine:
    """Reload the entry, optionally after changing its options -- which
    reloads it, as any rule edit does."""
    entry = engine.entry
    if options is None:
        assert await hass.config_entries.async_reload(entry.entry_id)
    else:
        hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN][entry.entry_id][DATA_ENGINE]
    assert reloaded is not engine
    return reloaded


@pytest.fixture(autouse=True)
def _storage(hass_storage):
    """Keep what the engine saves, in memory."""


async def test_cooldowns_and_retry_counts_survive_an_immediate_reload(hass):
    """Sooner than the delayed save: a rule edit reloads the entry."""
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    assert engine.escalation_ready(rule.rule_id)
    engine.arm_escalation_cooldown(rule.rule_id, 300)
    assert engine.count_retry(rule.rule_id, "light.kitchen") == 1
    assert engine.count_retry(rule.rule_id, "light.kitchen") == 2

    engine = await _reload(hass, engine)
    assert not engine.escalation_ready(rule.rule_id)
    assert engine.retry_counts == {rule.rule_id: {"light.kitchen": 2}}

    engine.clear_escalation_cooldown(rule.rule_id)
    engine.reset_retry_count(rule.rule_id)
    engine = await _reload(hass, engine)
    assert engine.escalation_ready(rule.rule_id)
    assert engine.retry_counts == {}


async def test_expired_cooldowns_are_not_persisted(hass):
    rule = make_light_rule()
    engine = await setup_rule(hass, rule)
    engine.arm_escalation_cooldown(rule.rule_id, -1)
    assert engine._data_to_save()["cooldowns"] == {}  # noqa: SLF001


async def test_retry_counts_of_deleted_rules_are_dropped_on_load(hass):
    engine = await setup_rule(hass, make_light_rule())
    engine.count_retry("gone", "light.kitchen")
    assert (await _reload(hass, engine)).retry_counts == {}


@pytest.mark.parametrize("fix", ["target restored", "rule deleted"])
async def test_stale_target_raises_a_repair_issue_until_fixed(hass, fix):
    rule = make_light_rule(area_ids=["missing-area"])
    engine = await setup_rule(hass, rule)
    issue_id = f"stale_target_{rule.rule_id}"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    options = {**engine.entry.options, OPT_RULES: {}}
    if fix == "target restored":
        area = ar.async_get(hass).async_create("Kitchen")
        fixed = make_light_rule(rule_id=rule.rule_id, area_ids=[area.id])
        options = dict(make_entry(fixed).options)
    await _reload(hass, engine, options)

    assert issues.async_get_issue(DOMAIN, issue_id) is None
