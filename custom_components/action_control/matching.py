"""Resolve which entities a service call actually targets, and which
configured rules apply to a given (domain, service, entity) combination.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any

from homeassistant.const import ENTITY_MATCH_ALL, ENTITY_MATCH_NONE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .models import Rule


def _ensure_list(value: Any) -> list[str]:
    if value is None or value == ENTITY_MATCH_NONE:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def _requested_entity_ids(hass: HomeAssistant, value: Any, domain: str | None) -> set[str]:
    """The entity ids named by a call, read the way Home Assistant reads them.

    The event carries the data as the caller wrote it, before the service
    schema normalizes it: a comma-separated string, mixed case, or "all".
    """
    if isinstance(value, str):
        value = value.split(",")
    entity_ids = {str(item).strip().lower() for item in _ensure_list(value)}
    entity_ids -= {"", ENTITY_MATCH_NONE}
    if ENTITY_MATCH_ALL in entity_ids:
        entity_ids.discard(ENTITY_MATCH_ALL)
        entity_ids.update(hass.states.async_entity_ids(domain))
    return entity_ids


def _is_watchable(ent_reg: er.EntityRegistry, entity_id: str) -> bool:
    """Whether an entity can be watched: a disabled one has no state at all,
    so it would fail every check. Unregistered (YAML) entities are kept."""
    entry = ent_reg.async_get(entity_id)
    return entry is None or entry.disabled_by is None


def _is_primary(entry: er.RegistryEntry) -> bool:
    """Whether targeting a device or an area reaches this entity.

    Home Assistant leaves out hidden entities and config/diagnostic ones (a
    child lock, a status LED): they only move when named explicitly.
    """
    return entry.hidden_by is None and entry.entity_category is None


def resolve_target_entities(
    hass: HomeAssistant, service_data: dict[str, Any], domain: str | None = None
) -> set[str]:
    """Resolve every entity a call_service event's data actually targets.

    entity_id/device_id/area_id/label_id/floor_id are expanded to concrete
    entity ids using the entity, device and area registries directly, so this
    keeps working across a wide range of Home Assistant versions instead of
    depending on the newer generic `helpers.target` resolver.

    It must apply the same filters Home Assistant does. An entity watched here
    but left alone by the call would look like a failure, and the retry --
    which names it explicitly -- would then command something nobody asked for.

    `domain` is the domain of the call: it is what "all" expands to.
    """
    entity_ids = _requested_entity_ids(hass, service_data.get("entity_id"), domain)
    device_ids = set(_ensure_list(service_data.get("device_id")))
    area_ids = set(_ensure_list(service_data.get("area_id")))
    label_ids = set(_ensure_list(service_data.get("label_id")))
    floor_ids = set(_ensure_list(service_data.get("floor_id")))

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    area_reg = ar.async_get(hass)

    for floor_id in floor_ids:
        area_ids.update(area.id for area in ar.async_entries_for_floor(area_reg, floor_id))

    for label_id in label_ids:
        # Labelled directly: hidden entities are left out, but a config or
        # diagnostic one was labelled on purpose.
        entity_ids.update(
            entry.entity_id
            for entry in er.async_entries_for_label(ent_reg, label_id)
            if entry.hidden_by is None
        )
        device_ids.update(
            device.id for device in dr.async_entries_for_label(dev_reg, label_id)
        )
        area_ids.update(area.id for area in ar.async_entries_for_label(area_reg, label_id))

    for device_id in device_ids:
        entity_ids.update(
            entry.entity_id
            for entry in er.async_entries_for_device(ent_reg, device_id)
            if _is_primary(entry)
        )

    for area_id in area_ids:
        entity_ids.update(
            entry.entity_id
            for entry in er.async_entries_for_area(ent_reg, area_id)
            if _is_primary(entry)
        )
        for device in dr.async_entries_for_area(dev_reg, area_id):
            entity_ids.update(
                entry.entity_id
                for entry in er.async_entries_for_device(ent_reg, device.id)
                # An entity given an area of its own is no longer in its
                # device's area.
                if _is_primary(entry) and not entry.area_id
            )

    return {
        entity_id for entity_id in entity_ids if _is_watchable(ent_reg, entity_id)
    }


def rule_matches_service(rule: Rule, domain: str, service: str) -> bool:
    """Whether a rule's domain/service filter applies to this call."""
    if domain not in rule.domains:
        return False
    if rule.services and service not in rule.services:
        return False
    return True


def _entity_area_id(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    if entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device is not None:
            return device.area_id
    return None


def _entity_label_ids(hass: HomeAssistant, entity_id: str) -> set[str]:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return set()
    labels = set(entry.labels or [])
    if entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device is not None:
            labels |= set(device.labels or [])
    return labels


def _entity_device_id(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    return entry.device_id if entry is not None else None


def _entity_names(hass: HomeAssistant, entity_id: str) -> set[str]:
    """The names an entity goes by: its own, and the one the UI displays.

    They differ for an entity named after its device: "Relay" on its own,
    "Garage module Relay" on screen.
    """
    names: set[str] = set()
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and (name := entry.name or entry.original_name):
        names.add(name)
    state = hass.states.get(entity_id)
    if state is not None:
        names.add(state.name)
    return names or {entity_id}


def entity_matches_rule(hass: HomeAssistant, rule: Rule, entity_id: str) -> bool:
    """Whether a specific entity satisfies a rule's targeting criteria."""
    if entity_id.split(".", 1)[0] not in rule.domains:
        return False

    if rule.entity_id_pattern and not fnmatchcase(
        entity_id, rule.entity_id_pattern
    ):
        return False

    # Exclusion wins over every include filter: it is what lets a rule cover a
    # whole domain while dropping the handful of entities that duplicate one
    # another (a switch also exposed as a light, and such).
    if entity_id in rule.entity_id_exclude:
        return False

    if rule.device_id_exclude and (
        _entity_device_id(hass, entity_id) in rule.device_id_exclude
    ):
        return False

    if any(
        fnmatchcase(entity_id, pattern)
        for pattern in rule.entity_id_exclude_patterns
    ):
        return False

    if rule.name_pattern:
        pattern = rule.name_pattern.lower()
        if not any(
            fnmatchcase(name.lower(), pattern) for name in _entity_names(hass, entity_id)
        ):
            return False

    if rule.area_ids and _entity_area_id(hass, entity_id) not in rule.area_ids:
        return False

    if rule.label_ids and not (_entity_label_ids(hass, entity_id) & set(rule.label_ids)):
        return False

    if rule.device_ids and _entity_device_id(hass, entity_id) not in rule.device_ids:
        return False

    return True
