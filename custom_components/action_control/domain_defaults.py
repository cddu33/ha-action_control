"""Built-in presets used to prefill the config-flow forms for common domains.

These are only defaults offered by the UI, never hardcoded matching logic:
a rule can target any domain, with any of these fields overridden or left
empty for a fully generic, state-only watchdog.
"""
from __future__ import annotations

from typing import Any

DOMAIN_PRESETS: dict[str, dict[str, Any]] = {
    "light": {
        "attributes_to_check": [
            "brightness",
            "rgb_color",
            "color_temp_kelvin",
            "xy_color",
        ],
        "tolerances": {
            "brightness": 5,
            "rgb_color": 5,
            "color_temp_kelvin": 100,
            "xy_color": 0.01,
        },
        "wait_for_change": False,
    },
    "switch": {
        "attributes_to_check": [],
        "tolerances": {},
        "wait_for_change": False,
    },
    "scene": {
        # Scenes have no meaningful attribute to compare (their state is a
        # last-activated timestamp, not a target to reach), so the preset is
        # intentionally empty: with no expected_state/expected_attributes,
        # a scene rule resolves immediately on the early-exit check, with no
        # retries -- the generic "no-op" behavior of the engine already does
        # the right thing here.
        "attributes_to_check": [],
        "tolerances": {},
        "wait_for_change": False,
    },
    "cover": {
        "attributes_to_check": [],
        "tolerances": {},
        "wait_for_change": True,
        "change_attribute": "current_position",
        "change_timeout": 45.0,
    },
    "vacuum": {
        "attributes_to_check": [],
        "tolerances": {},
        "wait_for_change": False,
    },
    "media_player": {
        "attributes_to_check": [],
        "tolerances": {},
        "wait_for_change": False,
    },
    "fan": {
        "attributes_to_check": ["percentage"],
        "tolerances": {"percentage": 5},
        "wait_for_change": False,
    },
    "humidifier": {
        "attributes_to_check": ["humidity"],
        "tolerances": {"humidity": 5},
        "wait_for_change": False,
    },
    "siren": {
        "attributes_to_check": [],
        "tolerances": {},
        "wait_for_change": False,
    },
}

# Domains that really are on/off. Anything else needs an explicit entry
# below: expecting "on" from a cover is how a rule fails forever.
ON_OFF_DOMAINS = frozenset(
    {
        "light",
        "switch",
        "fan",
        "siren",
        "input_boolean",
        "humidifier",
        "remote",
        "automation",
    }
)

# Acceptable states after a service call. Transitional states are included:
# a cover still travelling reports "opening", which is not a failure.
SERVICE_EXPECTED_STATES: dict[tuple[str, str], frozenset[str]] = {
    ("cover", "open_cover"): frozenset({"open", "opening"}),
    ("cover", "close_cover"): frozenset({"closed", "closing"}),
    ("valve", "open_valve"): frozenset({"open", "opening"}),
    ("valve", "close_valve"): frozenset({"closed", "closing"}),
    ("lock", "lock"): frozenset({"locked", "locking"}),
    ("lock", "unlock"): frozenset({"unlocked", "unlocking"}),
    ("lock", "open"): frozenset({"open", "opening", "unlocked"}),
    ("vacuum", "start"): frozenset({"cleaning"}),
    ("vacuum", "pause"): frozenset({"paused"}),
    ("vacuum", "stop"): frozenset({"idle"}),
    ("vacuum", "return_to_base"): frozenset({"returning", "docked"}),
    ("vacuum", "clean_spot"): frozenset({"cleaning"}),
    # Deliberately permissive: a player can go from "turning on" straight to
    # idle/playing/paused/buffering depending on the integration, and a
    # strict "on" would make most real players fail every single time.
    ("media_player", "turn_on"): frozenset({"on", "idle", "playing", "paused", "buffering"}),
    # Some players still report the deprecated "standby" once turned off.
    ("media_player", "turn_off"): frozenset({"off", "standby"}),
    ("media_player", "media_play"): frozenset({"playing", "buffering"}),
    ("media_player", "media_pause"): frozenset({"paused"}),
    ("media_player", "media_stop"): frozenset({"idle"}),
}

# Calls that imply no particular state but still overrule an earlier command: a
# cover stopped by hand must not be closed again by the check that was waiting
# for it to close.
OVERRIDING_SERVICES: frozenset[tuple[str, str]] = frozenset(
    {
        ("cover", "stop_cover"),
        ("cover", "set_cover_position"),
        ("valve", "stop_valve"),
        ("valve", "set_valve_position"),
    }
)

# On/off services, only applied to ON_OFF_DOMAINS.
ON_OFF_SERVICE_STATES: dict[str, frozenset[str]] = {
    "turn_on": frozenset({"on"}),
    "turn_off": frozenset({"off"}),
}

# Domains where "toggle" flips open/closed instead of on/off, as
# {domain: (states meaning open, expected when open, expected when closed)}.
TOGGLE_OPEN_CLOSE_DOMAINS: dict[str, tuple[frozenset[str], frozenset[str], frozenset[str]]] = {
    "cover": (
        frozenset({"open", "opening"}),
        frozenset({"closed", "closing"}),
        frozenset({"open", "opening"}),
    ),
    "valve": (
        frozenset({"open", "opening"}),
        frozenset({"closed", "closing"}),
        frozenset({"open", "opening"}),
    ),
}


def _brightness_pct_to_255(value: Any) -> Any:
    """Convert light.turn_on's brightness_pct to the brightness attribute."""
    try:
        return round(float(value) * 255 / 100)
    except (TypeError, ValueError):
        return value


def _mireds_to_kelvin(value: Any) -> Any:
    """Convert light.turn_on's legacy `color_temp` (mireds) to kelvin.

    Home Assistant accepted this key until 2026.1; installs on an older core
    still send it.
    """
    try:
        return round(1e6 / float(value))
    except (TypeError, ValueError, ZeroDivisionError):
        return value


# Service-data keys an attribute can be read from, when the key isn't the
# attribute's own name or needs converting. First key present in the call wins.
SERVICE_DATA_ATTRIBUTE_SOURCES: dict[
    tuple[str, str], dict[str, tuple[tuple[str, Any], ...]]
] = {
    ("cover", "set_cover_position"): {
        "current_position": (("position", None),),
    },
    ("cover", "set_cover_tilt_position"): {
        "current_tilt_position": (("tilt_position", None),),
    },
    ("valve", "set_valve_position"): {
        "current_position": (("position", None),),
    },
    ("light", "turn_on"): {
        "brightness": (
            ("brightness", None),
            ("brightness_pct", _brightness_pct_to_255),
        ),
        "color_temp_kelvin": (
            ("color_temp_kelvin", None),
            ("kelvin", None),
            ("color_temp", _mireds_to_kelvin),
        ),
    },
}
