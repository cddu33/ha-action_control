"""Shared fixtures for Action Control tests."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    setup_test_component_platform,
)

from custom_components.action_control.const import (
    DATA_ENGINE,
    DOMAIN,
    OPT_GLOBAL,
    OPT_RULES,
)
from custom_components.action_control.coordinator import ActionControlEngine
from custom_components.action_control.models import Rule


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Make custom_components/ discoverable during tests."""
    yield


def make_light_rule(**overrides) -> Rule:
    defaults = dict(
        name="Lights watchdog",
        domains=["light"],
        services=["turn_on", "turn_off", "toggle"],
        attributes_to_check=["brightness", "rgb_color"],
        tolerances={"brightness": 5, "rgb_color": 5},
        retries=2,
        retry_delay=0,
        check_delay=0,
    )
    defaults.update(overrides)
    return Rule(**defaults)


def make_cover_rule(**overrides) -> Rule:
    defaults = dict(
        name="Cover watchdog",
        domains=["cover"],
        services=["open_cover", "close_cover", "set_cover_position"],
        entity_id_pattern="cover.volet_*",
        wait_for_change=True,
        change_attribute="current_position",
        change_timeout=0.1,
        retries=1,
        escalation_enabled=True,
        escalation_action=[
            {"action": "script.restart_gateway", "data": {}}
        ],
        escalation_cooldown=300,
        escalation_replay_delay=0,
    )
    defaults.update(overrides)
    return Rule(**defaults)


def make_entry(rule: Rule, *, enabled: bool = True) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Action Control",
        options={
            OPT_RULES: {rule.rule_id: rule.to_dict()},
            OPT_GLOBAL: {"enabled": enabled},
        },
    )


def make_bench_rule(domain: str, services: list[str], **overrides: Any) -> Rule:
    """A rule for simulated devices. The delays are never 0: a check must not
    depend on the device answering within the same loop iteration."""
    defaults: dict[str, Any] = dict(
        name=f"{domain} watchdog",
        domains=[domain],
        services=services,
        retries=1,
        retry_delay=0.02,
        check_delay=0.02,
    )
    defaults.update(overrides)
    return Rule(**defaults)


async def setup_rule(
    hass: HomeAssistant, rule: Rule, *, enabled: bool = True
) -> ActionControlEngine:
    """Set the integration up with this single rule."""
    entry = make_entry(rule, enabled=enabled)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id][DATA_ENGINE]


async def setup_bench(
    hass: HomeAssistant,
    entities: Iterable[Entity],
    rule: Rule,
    *extra_platforms: dict[str, Any],
) -> tuple[ActionControlEngine, list[ServiceCall]]:
    """Set up simulated devices behind Home Assistant's real component for
    the rule's domain. Returns the engine and the notifications it sends."""
    domain = rule.domains[0]
    setup_test_component_platform(hass, domain, entities)
    config = {domain: [{"platform": "test"}, *extra_platforms]}
    assert await async_setup_component(hass, domain, config)
    engine = await setup_rule(hass, rule)
    return engine, record_notifications(hass)


def record(
    hass: HomeAssistant,
    domain: str,
    service: str,
    effect: Callable[[ServiceCall], Any] | None = None,
) -> list[ServiceCall]:
    """Register a fake service. Returns the calls it gets, the current one
    included by the time `effect` runs; without `effect` it does nothing."""
    calls: list[ServiceCall] = []

    @callback
    def _handle(call: ServiceCall) -> None:
        calls.append(call)
        if effect is not None:
            effect(call)

    hass.services.async_register(domain, service, _handle)
    return calls


def record_notifications(hass: HomeAssistant) -> list[ServiceCall]:
    return record(hass, "persistent_notification", "create")


async def send(
    hass: HomeAssistant, entity_id: str | list[str], service: str, **data: Any
) -> None:
    """Issue a command, without waiting for the check that follows it."""
    domain = (entity_id if isinstance(entity_id, str) else entity_id[0]).split(".", 1)[0]
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data})


async def command(
    hass: HomeAssistant, entity_id: str | list[str], service: str, **data: Any
) -> None:
    """Issue a command and wait until its check is over."""
    await send(hass, entity_id, service, **data)
    await hass.async_block_till_done()


def rule_sensor(hass: HomeAssistant, engine: ActionControlEngine, rule: Rule) -> str:
    """The entity id of a rule's status sensor."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{engine.entry.entry_id}_{rule.rule_id}"
    )
    assert entity_id is not None
    return entity_id
