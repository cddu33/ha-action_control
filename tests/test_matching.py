"""Tests for target resolution and rule-matching filters."""
from __future__ import annotations

from typing import Any

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.action_control import matching
from custom_components.action_control.models import Rule
from tests.conftest import make_light_rule


class Home:
    """A living room on the ground floor, holding one device with a switch.

    Area, device and entity each carry a label of their own.
    """

    def __init__(self, hass: HomeAssistant, **switch: Any) -> None:
        self.hass = hass
        labels = lr.async_get(hass)
        self.labels = {
            on: labels.async_create(on).label_id for on in ("area", "device", "entity")
        }
        self.floor_id = fr.async_get(hass).async_create("Ground").floor_id
        areas = ar.async_get(hass)
        self.area_id = areas.async_create(
            "Living room", floor_id=self.floor_id, labels={self.labels["area"]}
        ).id
        self.other_area_id = areas.async_create("Kitchen").id

        entry = MockConfigEntry(domain="test")
        entry.add_to_hass(hass)
        devices = dr.async_get(hass)
        self.device_id = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("test", "module")}
        ).id
        devices.async_update_device(
            self.device_id, area_id=self.area_id, labels={self.labels["device"]}
        )
        self.switch = er.async_get(hass).async_get_or_create(
            "switch", "test", "relay", device_id=self.device_id, **switch
        ).entity_id
        self.update_switch(labels={self.labels["entity"]})
        hass.states.async_set(self.switch, "off")

    def update_switch(self, **changes: Any) -> None:
        er.async_get(self.hass).async_update_entity(self.switch, **changes)

    def targets(self) -> dict[str, dict[str, Any]]:
        """Every indirect way of targeting the switch."""
        return {
            "floor": {"floor_id": [self.floor_id]},
            "area": {"area_id": self.area_id},
            "device": {"device_id": [self.device_id]},
            **{f"label on {on}": {"label_id": label} for on, label in self.labels.items()},
        }

    def reached_by(self) -> set[str]:
        return {
            name
            for name, target in self.targets().items()
            if matching.resolve_target_entities(self.hass, target) == {self.switch}
        }


# ---- which entities a call targets ----


@pytest.mark.parametrize(
    ("switch", "out_of_reach"),
    [
        ({}, set()),
        # Labelled directly, a config or diagnostic entity was meant.
        (
            {"entity_category": EntityCategory.CONFIG},
            {"floor", "area", "device", "label on area", "label on device"},
        ),
        (
            {"entity_category": EntityCategory.DIAGNOSTIC},
            {"floor", "area", "device", "label on area", "label on device"},
        ),
        ({"hidden_by": er.RegistryEntryHider.USER}, None),
        # No state at all: watching it would fail forever.
        ({"disabled_by": er.RegistryEntryDisabler.USER}, None),
    ],
)
async def test_indirect_targets_reach_what_home_assistant_does(hass, switch, out_of_reach):
    home = Home(hass, **switch)
    everything = set(home.targets())
    assert home.reached_by() == (set() if out_of_reach is None else everything - out_of_reach)

    # Named explicitly, any enabled entity is a target.
    named = matching.resolve_target_entities(hass, {"entity_id": home.switch})
    assert named == (set() if "disabled_by" in switch else {home.switch})


async def test_entity_with_its_own_area_does_not_follow_its_device(hass):
    home = Home(hass)
    home.update_switch(area_id=home.other_area_id)

    assert home.reached_by() == {"device", "label on device", "label on entity"}
    assert matching.resolve_target_entities(hass, {"area_id": home.other_area_id}) == {
        home.switch
    }


@pytest.mark.parametrize(
    ("entity_id", "expected"),
    [
        ("light.a", {"light.a"}),
        (["light.a", "light.b"], {"light.a", "light.b"}),
        ("light.a, Light.B", {"light.a", "light.b"}),
        ("all", {"light.a"}),
        (["all"], {"light.a"}),
        ("none", set()),
        (None, set()),
    ],
)
async def test_entity_ids_are_read_as_home_assistant_does(hass, entity_id, expected):
    hass.states.async_set("light.a", "on")
    hass.states.async_set("switch.b", "on")
    assert (
        matching.resolve_target_entities(hass, {"entity_id": entity_id}, "light") == expected
    )


# ---- which rules apply ----


@pytest.mark.parametrize(
    ("services", "domain", "service", "matches"),
    [
        (["turn_on"], "light", "turn_on", True),
        (["turn_on"], "light", "turn_off", False),
        (["turn_on"], "switch", "turn_on", False),
        ([], "light", "anything", True),
    ],
)
def test_rule_matches_service(services, domain, service, matches):
    rule = make_light_rule(services=services)
    assert matching.rule_matches_service(rule, domain, service) is matches


@pytest.mark.parametrize(
    ("filters", "entity_id", "matches"),
    [
        ({"domains": ["light"]}, "switch.lumiere_salon", False),
        ({"entity_id_pattern": "light.lum*"}, "light.lumiere_salon", True),
        ({"entity_id_pattern": "light.lum*"}, "light.couloir", False),
        ({"name_pattern": "SALON*"}, "light.lumiere_salon", True),
        ({"name_pattern": "salon*"}, "light.couloir", False),
        # What exclusions exist for: a switch also exposed as a light would
        # otherwise be verified twice for a single command.
        ({"entity_id_exclude": ["light.lumiere_salon"]}, "light.lumiere_salon", False),
        ({"entity_id_exclude": ["light.lumiere_salon"]}, "switch.lumiere_salon", True),
        ({"entity_id_exclude_patterns": ["x.*", "light.lum*"]}, "light.lumiere_salon", False),
        ({"entity_id_exclude_patterns": ["x.*", "light.lum*"]}, "switch.lumiere_salon", True),
        ({"entity_id_exclude_patterns": ["x.*", "light.lum*"]}, "light.couloir", True),
        # Exclusion wins over inclusion.
        (
            {
                "entity_id_pattern": "light.lum*",
                "entity_id_exclude_patterns": ["light.lumiere_salon"],
            },
            "light.lumiere_salon",
            False,
        ),
    ],
)
async def test_entity_matches_rule_by_id_and_name(hass, filters, entity_id, matches):
    hass.states.async_set("switch.lumiere_salon", "off", {"friendly_name": "Salon"})
    hass.states.async_set("light.lumiere_salon", "off", {"friendly_name": "Salon Lamp"})
    hass.states.async_set("light.couloir", "off", {"friendly_name": "Couloir"})
    rule = Rule(**{"domains": ["light", "switch"], **filters})
    assert matching.entity_matches_rule(hass, rule, entity_id) is matches


async def test_entity_matches_rule_by_area_label_and_device(hass):
    home = Home(hass)

    def matches(**filters: Any) -> bool:
        rule = Rule(domains=["switch"], **filters)
        return matching.entity_matches_rule(hass, rule, home.switch)

    assert matches(area_ids=[home.area_id])  # through its device
    assert not matches(area_ids=[home.other_area_id])
    assert matches(label_ids=[home.labels["entity"]])
    assert matches(label_ids=[home.labels["device"]])
    assert not matches(label_ids=["other"])
    assert matches(device_ids=[home.device_id])
    assert not matches(device_ids=["other"])
    assert not matches(device_id_exclude=[home.device_id])
    assert matches(device_id_exclude=["other"])

    home.update_switch(area_id=home.other_area_id)
    assert matches(area_ids=[home.other_area_id])
    assert not matches(area_ids=[home.area_id])


@pytest.mark.parametrize(
    ("pattern", "matches"), [("relay", True), ("garage*", True), ("kitchen*", False)]
)
async def test_name_pattern_matches_the_own_and_the_displayed_name(hass, pattern, matches):
    home = Home(hass, original_name="Relay", has_entity_name=True)
    hass.states.async_set(home.switch, "on", {"friendly_name": "Garage module Relay"})
    rule = Rule(domains=["switch"], name_pattern=pattern)
    assert matching.entity_matches_rule(hass, rule, home.switch) is matches
