"""Generic, tolerance-aware comparison of expected vs. actual state/attributes.

Scalars are compared with an absolute-value tolerance, list/tuple values
(rgb_color, xy_color, ...) element-wise with that same tolerance, anything
else (strings, booleans, None) by exact match. The expected state is a set,
not a single value, so transitional states like "opening" still pass.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from homeassistant.core import State
from homeassistant.util import color as color_util

from .domain_defaults import (
    ON_OFF_DOMAINS,
    ON_OFF_SERVICE_STATES,
    SERVICE_DATA_ATTRIBUTE_SOURCES,
    SERVICE_EXPECTED_STATES,
    TOGGLE_OPEN_CLOSE_DOMAINS,
)
from .models import ComparisonResult, Mismatch


def _as_state_set(expected_state: Any) -> frozenset[str] | None:
    """Normalize an expected state (str, iterable or None) to a set."""
    if expected_state is None:
        return None
    if isinstance(expected_state, str):
        return frozenset({expected_state})
    return frozenset(expected_state)


def format_expected_state(expected_state: Any) -> str | None:
    """Human-readable form of an expected state, for logs and notifications."""
    states = _as_state_set(expected_state)
    if states is None:
        return None
    return " | ".join(sorted(states))


def expected_states_for(
    domain: str, service: str, current_state: State | None
) -> frozenset[str] | None:
    """Acceptable states after `domain.service`, or None if it implies none."""
    if service == "toggle":
        if domain in TOGGLE_OPEN_CLOSE_DOMAINS:
            open_states, when_open, when_closed = TOGGLE_OPEN_CLOSE_DOMAINS[domain]
            is_open = current_state is not None and current_state.state in open_states
            return when_open if is_open else when_closed
        if domain in ON_OFF_DOMAINS:
            was_on = current_state is not None and current_state.state == "on"
            return frozenset({"off"}) if was_on else frozenset({"on"})
        return None

    expected = SERVICE_EXPECTED_STATES.get((domain, service))
    if expected is not None:
        return expected
    if domain in ON_OFF_DOMAINS:
        return ON_OFF_SERVICE_STATES.get(service)
    return None


# (domain, service) -> (service-data keys holding the requested value, the
# state attributes holding the entity's own minimum and maximum).
_OUT_OF_RANGE_EXCLUSIONS: dict[tuple[str, str], tuple[tuple[str, ...], str, str]] = {
    ("climate", "set_temperature"): (
        ("temperature", "target_temp_low", "target_temp_high"),
        "min_temp",
        "max_temp",
    ),
    ("climate", "set_humidity"): (("humidity",), "min_humidity", "max_humidity"),
    ("humidifier", "set_humidity"): (("humidity",), "min_humidity", "max_humidity"),
}


def _rejected_by_range(
    service_data: dict[str, Any],
    current_state: State | None,
    value_keys: tuple[str, ...],
    min_attr: str,
    max_attr: str,
) -> bool:
    """Whether Home Assistant's own entity-service layer will reject this call.

    climate.set_temperature/set_humidity and humidifier.set_humidity are
    validated against the entity's own min/max *before* the entity ever sees
    the call: outside that range, Home Assistant raises
    ServiceValidationError and nothing changes. Expecting the raw requested
    value is a failure every time, and retrying only repeats the rejection.
    """
    attributes = current_state.attributes if current_state is not None else {}
    low = attributes.get(min_attr)
    high = attributes.get(max_attr)
    for key in value_keys:
        if key not in service_data:
            continue
        try:
            value = float(service_data[key])
        except (TypeError, ValueError):
            continue
        if isinstance(low, (int, float)) and value < low:
            return True
        if isinstance(high, (int, float)) and value > high:
            return True
    return False


def compute_expected(
    domain: str,
    service: str,
    service_data: dict[str, Any],
    attributes_to_check: list[str],
    current_state: State | None,
) -> tuple[frozenset[str] | None, dict[str, Any]]:
    """Derive the expected state(s) and attributes for a just-issued call."""
    exclusion = _OUT_OF_RANGE_EXCLUSIONS.get((domain, service))
    if exclusion and _rejected_by_range(service_data, current_state, *exclusion):
        return None, {}

    expected_state = expected_states_for(domain, service, current_state)

    sources = SERVICE_DATA_ATTRIBUTE_SOURCES.get((domain, service), {})
    expected_attributes: dict[str, Any] = {}
    for attr in attributes_to_check:
        for data_key, convert in sources.get(attr, ((attr, None),)):
            if data_key in service_data:
                value = service_data[data_key]
                expected_attributes[attr] = convert(value) if convert else value
                break

    adjuster = _ON_STATE_ADJUSTERS.get(domain)
    if adjuster is not None and expected_state == frozenset({"on"}):
        expected_state, expected_attributes = adjuster(
            service_data, attributes_to_check, expected_attributes, current_state
        )
    # A light, switch or fan that is off has no brightness or color to
    # compare: a toggle that turns it off with brightness in its data must not
    # then expect that brightness.
    if expected_state == frozenset({"off"}):
        expected_attributes = {}

    return expected_state, expected_attributes


_LIGHT_COLOR_MODES = frozenset({"hs", "xy", "rgb", "rgbw", "rgbww"})
_LIGHT_COLOR_ATTRIBUTES = ("rgb_color", "xy_color", "hs_color")
# How far apart, in CIE xy, a reported color may be from the requested one.
# A bulb can only show colors inside its gamut and moves anything outside to
# the nearest edge: up to 0.047 for a saturated green on the usual Zigbee/Hue
# gamut (0.056 on Hue's gamut A). Colors one would call different sit at least
# 0.09 apart (blue/purple 0.09, red/orange 0.12).
LIGHT_XY_TOLERANCE = 0.06


def _adjust_light_on(
    service_data: dict[str, Any],
    attributes_to_check: list[str],
    expected_attributes: dict[str, Any],
    current_state: State | None,
) -> tuple[frozenset[str] | None, dict[str, Any]]:
    """Expect what Home Assistant will really make of a light turn-on.

    The light component turns a light off when asked for brightness 0, drops
    what the light cannot do, converts colors to the light's own color space
    and emulates a color temperature the light has no mode for -- which then
    reports no color_temp_kelvin at all. Expecting the raw service data in
    those cases is a failure every single time.
    """
    if "flash" in service_data or "effect" in service_data:
        # A flash blinks the light and leaves it as it was; an effect can
        # change brightness and color however it likes: nothing to verify.
        return None, {}

    for key in ("brightness", "brightness_pct"):
        if key in service_data and _is_zero(service_data[key]):
            return frozenset({"off"}), {}

    expected_state = frozenset({"on"})
    for key in ("brightness_step", "brightness_step_pct"):
        if key in service_data and _is_negative(service_data[key]):
            # Dimming down past the bottom turns the light off, and the
            # brightness it starts from may not be reported yet -- a dimmer
            # button held down sends steps faster than most lights answer.
            expected_state = frozenset({"on", "off"})

    attributes = current_state.attributes if current_state is not None else {}
    modes = attributes.get("supported_color_modes")
    if not modes:
        # Capabilities unknown (no state yet, or a legacy light): keep
        # comparing what was asked for.
        return expected_state, expected_attributes

    modes = set(modes)
    expected = dict(expected_attributes)
    if modes <= {"onoff"}:
        expected.pop("brightness", None)

    if "entity_id" in attributes:
        # A light group: its color/color-temp is a mean across whichever
        # "on" members happen to report it, with the color mode itself
        # picked by a majority vote among them -- neither is predictable
        # from a single member's math, so a mixed group's color is never
        # verified. State and brightness (forwarded and reported as-is by
        # every member) are unaffected.
        expected.pop("color_temp_kelvin", None)
        for attr in _LIGHT_COLOR_ATTRIBUTES:
            expected.pop(attr, None)
        return expected_state, expected

    if "color_temp" not in modes:
        expected.pop("color_temp_kelvin", None)
    elif (kelvin := _as_number(expected.get("color_temp_kelvin"))) is not None:
        # A light only goes as warm or as cold as it can; asking beyond its
        # range lands on the nearest end of it.
        low = attributes.get("min_color_temp_kelvin")
        high = attributes.get("max_color_temp_kelvin")
        if isinstance(low, (int, float)):
            kelvin = max(kelvin, low)
        if isinstance(high, (int, float)):
            kelvin = min(kelvin, high)
        expected["color_temp_kelvin"] = kelvin

    checks_color = any(attr in attributes_to_check for attr in _LIGHT_COLOR_ATTRIBUTES)
    for attr in _LIGHT_COLOR_ATTRIBUTES:
        expected.pop(attr, None)
    if checks_color and modes & _LIGHT_COLOR_MODES:
        expected.update(_expected_light_color(service_data, attributes, modes))
    if (
        "color_temp_kelvin" in expected_attributes
        and "color_temp" not in modes
        and modes & _LIGHT_COLOR_MODES
    ):
        # No white channel to set: Home Assistant shows that temperature in
        # color instead, and the light reports it as a color.
        expected.update(_emulated_color_temp(expected_attributes["color_temp_kelvin"]))
    return expected_state, expected


def _adjust_siren_on(
    service_data: dict[str, Any],
    attributes_to_check: list[str],
    expected_attributes: dict[str, Any],
    current_state: State | None,
) -> tuple[frozenset[str] | None, dict[str, Any]]:
    """A siren with a `duration` auto-reverts off on its own: nothing to verify."""
    if "duration" in service_data:
        return None, {}
    return frozenset({"on"}), expected_attributes


# Per-domain adjustment of the "on" state Home Assistant will really end up
# in, keyed by domain and triggered once expected_states_for() has already
# resolved to "on" -- a toggle that turns something on goes through here too.
_ON_STATE_ADJUSTERS: dict[
    str,
    Callable[
        [dict[str, Any], list[str], dict[str, Any], State | None],
        tuple[frozenset[str] | None, dict[str, Any]],
    ],
] = {
    "light": _adjust_light_on,
    "siren": _adjust_siren_on,
}


def _emulated_color_temp(kelvin: Any) -> dict[str, Any]:
    try:
        hue, sat = color_util.color_temperature_to_hs(float(kelvin))
    except (TypeError, ValueError):
        return {}
    return {"xy_color": _rounded_xy(color_util.color_hs_to_xy(hue, sat))}


def _expected_light_color(
    service_data: dict[str, Any], attributes: Any, modes: set[str]
) -> dict[str, Any]:
    """The color a light should report back, in whichever form is reliable.

    rgb_color is only a faithful echo on a light that works in RGB. Everywhere
    else it is recomputed from what the light stores (xy, hs, rgbw...), at full
    intensity and clipped to the bulb's gamut, so the chromaticity (xy_color)
    is compared instead -- computed the way Home Assistant converts the request
    for that light.
    """
    try:
        if "xy_color" in service_data:
            x, y = service_data["xy_color"]
            return {"xy_color": [round(float(x), 4), round(float(y), 4)]}
        if "hs_color" in service_data:
            hue, sat = service_data["hs_color"]
            return {"xy_color": _rounded_xy(color_util.color_hs_to_xy(float(hue), float(sat)))}
        rgb: tuple[int, ...] | None = None
        if "rgb_color" in service_data:
            rgb = tuple(int(v) for v in service_data["rgb_color"])
        elif "rgbw_color" in service_data:
            rgb = color_util.color_rgbw_to_rgb(*(int(v) for v in service_data["rgbw_color"]))
        elif "rgbww_color" in service_data:
            low = attributes.get("min_color_temp_kelvin")
            high = attributes.get("max_color_temp_kelvin")
            if not low or not high:
                return {}
            rgb = color_util.color_rgbww_to_rgb(
                *(int(v) for v in service_data["rgbww_color"]), int(low), int(high)
            )
        elif "color_name" in service_data:
            rgb = tuple(color_util.color_name_to_rgb(str(service_data["color_name"])))
    except (TypeError, ValueError):
        return {}
    if rgb is None or len(rgb) != 3:
        return {}
    if max(rgb) <= 0:
        return {}
    if "rgb" in modes:
        return {"rgb_color": list(rgb)}
    if "hs" in modes and not modes & {"rgbw", "rgbww"}:
        # Home Assistant converts to hs, which keeps the hue but not the
        # intensity: the light reports the color at full intensity. Through
        # rgbw, rgbww or xy the intensity survives.
        peak = max(rgb)
        rgb = tuple(round(v * 255 / peak) for v in rgb)
    return {"xy_color": _rounded_xy(color_util.color_RGB_to_xy(*rgb))}


def _rounded_xy(xy: tuple[float, float]) -> list[float]:
    return [round(xy[0], 4), round(xy[1], 4)]


def _as_number(value: Any) -> int | float | None:
    """A number, also when written as text: `brightness: "200"` in YAML.

    The event carries the data before the service schema converts it.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _is_negative(value: Any) -> bool:
    try:
        return float(value) < 0
    except (TypeError, ValueError):
        return False


def _is_zero(value: Any) -> bool:
    try:
        return float(value) == 0
    except (TypeError, ValueError):
        return False


def _normalized_rgb(value: Any) -> Any:
    """Scale an RGB triple so its brightest channel is 255.

    Lights driven in hs or xy report rgb_color at full intensity -- brightness
    is a separate attribute -- so [200, 0, 0] comes back as [255, 0, 0]. The
    hue is what was asked for; comparing the raw values would call it a
    failure.
    """
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return value
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
        return value
    peak = max(value)
    if peak <= 0:
        return value
    return [v * 255 / peak for v in value]


def _xy_match(expected: Any, actual: Any, tolerance: float) -> bool:
    """Distance between two CIE xy points, the measure gamut clipping moves."""
    try:
        ex, ey = (float(v) for v in expected)
        ax, ay = (float(v) for v in actual)
    except (TypeError, ValueError):
        return _values_match(expected, actual, tolerance)
    return ((ex - ax) ** 2 + (ey - ay) ** 2) ** 0.5 <= tolerance


def _values_match(expected: Any, actual: Any, tolerance: float) -> bool:
    if expected is None:
        return True
    if actual is None:
        return False
    if isinstance(expected, (list, tuple)) and isinstance(actual, (list, tuple)):
        if len(expected) != len(actual):
            return False
        return all(
            _values_match(exp_item, act_item, tolerance)
            for exp_item, act_item in zip(expected, actual, strict=True)
        )
    if isinstance(expected, str) and isinstance(actual, (int, float)):
        expected = _as_number(expected)
        if expected is None:
            return False
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        return abs(float(expected) - float(actual)) <= tolerance
    return expected == actual


def _fan_speed_match(expected: Any, actual: State, tolerance: float) -> bool:
    """Compare a fan's percentage, given that it only has so many speeds.

    50 % sent to a three-speed fan lands on 33 or 66 depending on how its
    integration rounds. A percentage that is one of the fan's own speeds gets
    no such leeway, and neither does a fan that stayed off.
    """
    value = actual.attributes.get("percentage")
    if _values_match(expected, value, tolerance):
        return True
    step = _as_number(actual.attributes.get("percentage_step"))
    requested = _as_number(expected)
    if not step or step <= 0 or not requested or requested <= 0:
        return False
    speed = requested / step
    # Percentages are reported as integers: within 1 % is the same speed.
    if abs(round(speed) * step - requested) <= 1:
        return _values_match(round(speed) * step, value, max(tolerance, 1))
    return any(
        _values_match(index * step, value, 1)
        for index in (math.floor(speed), math.ceil(speed))
        if index > 0
    )


def compare(
    expected_state: Any,
    expected_attributes: dict[str, Any],
    tolerances: dict[str, float],
    actual: State | None,
) -> ComparisonResult:
    """Compare the current state/attributes of an entity against expectations."""
    mismatches: list[Mismatch] = []
    expected_states = _as_state_set(expected_state)
    expected_label = format_expected_state(expected_states)

    if actual is None:
        mismatches.append(Mismatch("state", expected_label, None))
        for attr, expected in expected_attributes.items():
            mismatches.append(Mismatch(attr, expected, None))
        return ComparisonResult(ok=False, mismatches=mismatches)

    if expected_states is not None and actual.state not in expected_states:
        mismatches.append(Mismatch("state", expected_label, actual.state))

    for attr, expected in expected_attributes.items():
        actual_value = actual.attributes.get(attr)
        tolerance = tolerances.get(attr, 0)
        if attr == "rgb_color":
            # Raw or at full intensity: lights report either.
            matched = _values_match(expected, actual_value, tolerance) or _values_match(
                _normalized_rgb(expected), _normalized_rgb(actual_value), tolerance
            )
        elif attr == "xy_color":
            matched = _xy_match(expected, actual_value, max(tolerance, LIGHT_XY_TOLERANCE))
        elif attr == "percentage" and actual.domain == "fan":
            matched = _fan_speed_match(expected, actual, tolerance)
        else:
            matched = _values_match(expected, actual_value, tolerance)
        if not matched:
            mismatches.append(Mismatch(attr, expected, actual_value))

    return ComparisonResult(ok=not mismatches, mismatches=mismatches)
