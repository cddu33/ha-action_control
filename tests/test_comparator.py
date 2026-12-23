"""Unit tests for what a call is expected to do, and the comparison with it."""
from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import State

from custom_components.action_control import comparator

ON = frozenset({"on"})
OFF = frozenset({"off"})
OPENING = frozenset({"open", "opening"})
CLOSING = frozenset({"closed", "closing"})


def _light(state: str = "on", **attrs: Any) -> State:
    return State("light.test", state, attrs)


# ---- compare ----


@pytest.mark.parametrize(
    ("expected_state", "expected", "tolerances", "actual", "mismatched"),
    [
        ("on", {"brightness": 200}, {"brightness": 5}, _light(brightness=203), []),
        ("on", {"brightness": 200}, {"brightness": 5}, _light(brightness=150), ["brightness"]),
        ("on", {"brightness": 200}, {}, _light(), ["brightness"]),
        ("on", {"brightness": 200}, {}, None, ["state", "brightness"]),
        ("off", {}, {}, _light("on"), ["state"]),
        # Not expected, not compared.
        ("on", {}, {}, _light(brightness=42), []),
        # Transitional states are accepted.
        (OPENING, {}, {}, State("cover.test", "opening"), []),
        # Anything not numeric: exact match.
        (None, {"effect": "colorloop"}, {}, _light(effect="none"), ["effect"]),
        (None, {"effect": "colorloop"}, {}, _light(effect="colorloop"), []),
        # Lists: element by element, never across lengths.
        ("on", {"hs_color": [10, 90]}, {"hs_color": 5}, _light(hs_color=(12, 88)), []),
        ("on", {"hs_color": [10, 90]}, {"hs_color": 5}, _light(hs_color=(12, 50)), ["hs_color"]),
        ("on", {"hs_color": [10, 90]}, {"hs_color": 5}, _light(hs_color=(12,)), ["hs_color"]),
        # rgb_color: as reported, or at full intensity (an hs or xy light).
        ("on", {"rgb_color": [255, 0, 0]}, {"rgb_color": 5}, _light(rgb_color=(252, 3, 1)), []),
        ("on", {"rgb_color": [200, 0, 0]}, {"rgb_color": 5}, _light(rgb_color=(255, 0, 0)), []),
        (
            "on",
            {"rgb_color": [255, 0, 0]},
            {"rgb_color": 5},
            _light(rgb_color=(255, 50, 0)),
            ["rgb_color"],
        ),
        # Numbers written as text in the call.
        ("on", {"brightness": "200"}, {"brightness": 5}, _light(brightness=203), []),
        ("on", {"brightness": "100"}, {}, _light(brightness=200), ["brightness"]),
        ("on", {"brightness": "bright"}, {}, _light(brightness=200), ["brightness"]),
    ],
)
def test_compare(expected_state, expected, tolerances, actual, mismatched):
    result = comparator.compare(expected_state, expected, tolerances, actual)
    assert [mismatch.attribute for mismatch in result.mismatches] == mismatched
    assert result.ok is not bool(mismatched)


@pytest.mark.parametrize(
    ("requested", "reported", "matches"),
    [
        (50, 33, True),
        (50, 66, True),
        (50, 100, False),
        # 66 % is one of its speeds: no leeway.
        (66, 66, True),
        (66, 33, False),
        (66, 100, False),
        # A fan that stayed off did not obey.
        (10, 0, False),
        (0, 33, False),
    ],
)
def test_three_speed_fan_accepts_the_neighbouring_speeds_only(requested, reported, matches):
    fan = State("fan.test", "on", {"percentage": reported, "percentage_step": 100 / 3})
    result = comparator.compare(None, {"percentage": requested}, {"percentage": 5}, fan)
    assert result.ok is matches


# ---- the state a service implies ----


@pytest.mark.parametrize(
    ("domain", "service", "current", "expected"),
    [
        ("light", "turn_on", None, ON),
        ("light", "toggle", "on", OFF),
        ("light", "toggle", None, ON),
        ("cover", "open_cover", None, OPENING),
        ("cover", "toggle", "open", CLOSING),
        ("cover", "toggle", "closed", OPENING),
        ("cover", "stop_cover", "open", None),
        ("climate", "turn_on", "heat", None),
        ("climate", "toggle", "heat", None),
        ("vacuum", "start", None, frozenset({"cleaning"})),
        ("vacuum", "clean_spot", None, frozenset({"cleaning"})),
        ("vacuum", "pause", None, frozenset({"paused"})),
        ("vacuum", "stop", None, frozenset({"idle"})),
        ("vacuum", "return_to_base", None, frozenset({"returning", "docked"})),
        (
            "media_player",
            "turn_on",
            None,
            frozenset({"on", "idle", "playing", "paused", "buffering"}),
        ),
        ("media_player", "turn_off", None, frozenset({"off", "standby"})),
        ("media_player", "media_pause", None, frozenset({"paused"})),
    ],
)
def test_expected_state_of_a_service(domain, service, current, expected):
    state = State(f"{domain}.test", current) if current else None
    assert comparator.compute_expected(domain, service, {}, [], state) == (expected, {})


# ---- the attributes a call carries ----


@pytest.mark.parametrize(
    ("call", "data", "checked", "expected"),
    [
        (
            "light.turn_on",
            {"brightness": 128, "rgb_color": [1, 2, 3]},
            ["brightness", "rgb_color", "xy_color"],
            {"brightness": 128, "rgb_color": [1, 2, 3]},
        ),
        ("light.turn_on", {"brightness_pct": 50}, ["brightness"], {"brightness": 128}),
        # Legacy mireds, accepted until HA 2026.1; the explicit key wins.
        (
            "light.turn_on",
            {"color_temp": 370},
            ["color_temp_kelvin"],
            {"color_temp_kelvin": 2703},
        ),
        (
            "light.turn_on",
            {"color_temp_kelvin": 2700, "color_temp": 250},
            ["color_temp_kelvin"],
            {"color_temp_kelvin": 2700},
        ),
        (
            "cover.set_cover_position",
            {"position": 42},
            ["current_position"],
            {"current_position": 42},
        ),
    ],
)
def test_expected_attributes_from_service_data(call, data, checked, expected):
    _, attributes = comparator.compute_expected(*call.split("."), data, checked, None)
    assert attributes == expected


# ---- what Home Assistant really makes of a light turn-on ----

_CT_LIGHT = {
    "supported_color_modes": ["color_temp"],
    "min_color_temp_kelvin": 2700,
    "max_color_temp_kelvin": 6500,
}


@pytest.mark.parametrize(
    ("service", "data", "light", "expected"),
    [
        ("turn_on", {"brightness": 0}, {}, (OFF, {})),
        ("turn_on", {"brightness_pct": 0}, {}, (OFF, {})),
        ("toggle", {"brightness": 200}, {}, (OFF, {})),
        # An effect can change anything: nothing to verify.
        ("turn_on", {"effect": "rainbow", "brightness": 9}, {}, (None, {})),
        # Beyond its range, a light goes to the nearest end of it.
        ("turn_on", {"color_temp_kelvin": 2000}, _CT_LIGHT, (ON, {"color_temp_kelvin": 2700})),
        ("turn_on", {"color_temp_kelvin": "2000"}, _CT_LIGHT, (ON, {"color_temp_kelvin": 2700})),
        ("turn_on", {"color_temp_kelvin": 9000}, _CT_LIGHT, (ON, {"color_temp_kelvin": 6500})),
        # What the light cannot report is dropped.
        (
            "turn_on",
            {"brightness": 100, "rgb_color": [255, 0, 0]},
            {"supported_color_modes": ["onoff"]},
            (ON, {}),
        ),
        # A group's color is a mean of its members', in a mode picked by
        # majority vote: not predictable, so never verified.
        (
            "turn_on",
            {"rgb_color": [0, 0, 255], "color_temp_kelvin": 4000, "brightness": 150},
            {"supported_color_modes": ["rgb", "color_temp"], "entity_id": ["light.a"]},
            (ON, {"brightness": 150}),
        ),
    ],
)
def test_expected_outcome_of_a_light_command(service, data, light, expected):
    checked = ["brightness", "rgb_color", "xy_color", "color_temp_kelvin"]
    result = comparator.compute_expected("light", service, data, checked, _light(**light))
    assert result == expected


def test_an_emulated_color_temp_is_checked_as_a_color():
    # A color-only light emulates a color temperature in hs: it then reports
    # no color_temp_kelvin at all, but the color it shows instead.
    _, expected = comparator.compute_expected(
        "light",
        "turn_on",
        {"color_temp_kelvin": 3000},
        ["color_temp_kelvin"],
        _light(supported_color_modes=["hs"]),
    )
    assert set(expected) == {"xy_color"}
    assert comparator.compare("on", expected, {}, _light(xy_color=(0.49, 0.38))).ok


# ---- calls Home Assistant rejects, or that undo themselves ----


@pytest.mark.parametrize(
    ("call", "data", "limits", "expected"),
    [
        ("climate.set_temperature", {"temperature": 21}, (7, 35), {"temperature": 21}),
        ("climate.set_temperature", {"temperature": 5}, (7, 35), {}),
        ("climate.set_temperature", {"temperature": 40}, (7, 35), {}),
        # No limits reported: nothing says it would be rejected.
        ("climate.set_temperature", {"temperature": 500}, None, {"temperature": 500}),
        ("humidifier.set_humidity", {"humidity": 95}, (30, 80), {}),
    ],
)
def test_out_of_range_setpoints_are_not_verified(call, data, limits, expected):
    domain, service = call.split(".")
    attribute = next(iter(data))
    unit = "temp" if attribute == "temperature" else "humidity"
    attributes = {f"min_{unit}": limits[0], f"max_{unit}": limits[1]} if limits else {}
    state = State(f"{domain}.test", "on", attributes)
    assert comparator.compute_expected(domain, service, data, [attribute], state) == (
        None,
        expected,
    )


@pytest.mark.parametrize(
    ("service", "data", "expected"),
    [
        ("turn_on", {"duration": 5}, None),
        ("toggle", {"duration": 5}, None),
        ("turn_on", {"tone": "alarm"}, ON),
    ],
)
def test_a_siren_with_a_duration_is_not_verified(service, data, expected):
    siren = State("siren.test", "off")
    assert comparator.compute_expected("siren", service, data, [], siren) == (expected, {})
