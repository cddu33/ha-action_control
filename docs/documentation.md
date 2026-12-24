# Action Control — Documentation

*[English](documentation.md) | [Français](documentation.fr.md)*

## Table of contents

- [How it works](#how-it-works)
- [Configuring rules](#configuring-rules)
- [Rule reference](#rule-reference)
- [What gets compared](#what-gets-compared)
- [Status sensor](#status-sensor)
- [Recipes](#recipes)
- [Debug logging](#debug-logging)
- [Known limitations](#known-limitations)

## How it works

Action Control listens to Home Assistant's internal `call_service` event —
the event fired for *every* service call, regardless of what triggered it
(a person, an automation, a script, a voice assistant, another
integration). For each rule you have configured, on a matching call it:

1. **Resolves the target entities** — from `entity_id`, `device_id`,
   `area_id`, `label_id` and/or `floor_id` on the call, using the entity,
   device and area registries, then keeps only the entities that also pass
   the rule's own filters (domain, patterns, areas, labels, devices).
   Disabled entities, and entities with no state at all, are skipped: they
   could only ever fail the check. As in Home Assistant itself, targeting a
   device, an area or a floor leaves out hidden entities and configuration/
   diagnostic ones (a child lock, a status LED), and an entity given an area
   of its own no longer follows its device's. `entity_id: all` means every
   entity of the called domain.
2. **Computes what to expect** — the state the service implies, plus the
   attributes the call actually carried. This happens synchronously, in
   the event callback itself, so a `toggle` is judged against the state as
   it was the instant the command was issued. See [What gets
   compared](#what-gets-compared).
3. **Checks for an immediate match.** If the entity already reflects the
   requested state/attributes the instant the event fires (a no-op
   command, or one the target integration applied instantly), the rule
   resolves immediately — no delay, no notification.
4. Otherwise, depending on the mode:
   - **Delay mode** (the default): waits `check_delay` seconds, then
     compares the entity's state/attributes against what was requested,
     with tolerance. On a mismatch it re-issues the command and retries up
     to `retries` times, `retry_delay` seconds apart. Worst case:
     `check_delay + retries × retry_delay`.
   - **Movement mode** (`wait_for_change`, the default for covers):
     instead of comparing a snapshot after a fixed delay, waits up to
     `change_timeout` seconds for `change_attribute` to actually start
     changing (an entity turning unavailable is not a change). If it doesn't, that is the failure — the command is
     re-issued and the wait starts over, up to `retries` times.
     `retry_delay` is not used in this mode; worst case:
     `(retries + 1) × change_timeout`. If the entity has never reported
     `change_attribute` at all — a plain open/close cover with no position
     feedback, for instance — there is nothing that could ever "change", so
     the rule falls back to Delay mode automatically instead of waiting out
     the full timeout every single time. A call that asks for a position
     (`set_cover_position`) is satisfied at once if the cover is already
     within 2 % of it, or within the tolerance set on that attribute;
     otherwise it only has to start moving, not to arrive.
5. **On persistent failure**, if escalation is enabled and its cooldown
   has elapsed: runs the configured recovery action, arms the cooldown,
   waits `escalation_replay_delay` seconds, then replays the original
   command once more. Other entities of the rule that fail in the meantime
   wait for that same recovery and are replayed after it too.
6. **Notifies** you (persistent notification and/or a `notify.*` service)
   with what was expected vs. what was actually observed.

```mermaid
flowchart TD
    A["call_service event"] --> B{"Self-issued context?"}
    B -->|yes| Z1["Ignored — anti-loop"]
    B -->|no| C{"Matches a rule?"}
    C -->|no| Z2["Nothing to watch"]
    C -->|yes| D["Resolve target entities,<br/>compute the expected state"]
    D --> E{"Already satisfied?"}
    E -->|yes| OK["ok"]
    E -->|no| F{"Verification mode"}
    F -->|Delay| G["Wait check_delay,<br/>compare with tolerance"]
    F -->|Movement| H["Wait up to change_timeout for<br/>change_attribute to start moving"]
    G --> I{"Satisfied?"}
    H --> I
    I -->|yes| OK
    I -->|no| J{"Retries left?"}
    J -->|yes| K["Re-issue the command<br/>delay grows per backoff mode"]
    K --> F
    J -->|no| L{"Escalation on, and cooldown elapsed<br/>or recovery under way?"}
    L -->|no| FAIL["failed"]
    L -->|yes| M["Run the recovery action"]
    M --> N{"Verify it?"}
    N -->|yes| O["Re-run it until the check entity<br/>reaches its expected state"]
    N -->|no| P["Wait escalation_replay_delay"]
    O --> P
    P --> Q["Replay the original command"]
    Q --> ESC["escalated"]
    FAIL --> R["Notify"]
    ESC --> R
```

Each retry re-issues the command for that one entity: the original target
keys (`entity_id`, `device_id`, `area_id`, `label_id`, `floor_id`) are
replaced by that entity's id, and the rest of the service data is kept
as-is — with two exceptions:

- a `toggle` is re-issued as the service it stood for (`turn_on`/`turn_off`,
  `open_cover`/`close_cover`, ...): re-issued as a toggle, it would flip the
  entity as it is *now*, turning off a light that came on with the wrong
  brightness;
- relative or one-off parameters (`brightness_step`, `brightness_step_pct`,
  `flash`) are left out, so a retry never dims the light one more step or
  blinks it again.

Only one run at a time per (rule, entity) pair, and the newest command
wins: if the same entity is commanded again while a check is still in
flight — a light asked to turn on, then off a few seconds later — the older
check is cancelled on the spot. It stops waiting, never retries, escalates
or replays a command that no longer reflects what was asked, and the new
command is verified right away instead of queueing behind it. The one
thing a cancellation doesn't cut short is a recovery action already
running: it is left to finish, since stopping it halfway could leave a
gateway switched off, but the command it was meant to rescue is not
replayed after it. Several rules matching the same call each run
independently.

A command that sets the entity's state — `turn_on`, `turn_off`, `toggle`,
`open_cover`, `lock`, ... — or that stops or repositions a cover or valve
(`stop_cover`, `set_cover_position`, `stop_valve`, `set_valve_position`)
cancels the checks of **every** rule watching that entity, not only of the rules that watch that service: a rule
limited to `light.turn_on` drops its check when the light is turned off,
rather than reporting it as failing and switching it back on. A call that
only adjusts the entity (`set_temperature`, `set_humidity`, ...)
cancels only the checks of rules that watch it.

### Anti-loop protection

Every command Action Control re-issues (a retry, the escalation action
itself, or the post-escalation replay) carries its own freshly created
Home Assistant `Context`, remembered internally for 120 seconds — and, for
the escalation action, for as long as it runs plus 120 seconds, so it may
include long delays. The event
listener recognizes and ignores any `call_service` event carrying one of
these self-issued contexts *before* any processing — this is what prevents
a retry from re-triggering the same or another rule, with no guard entity
and no extra configuration.

That memory is intentionally in-process only (a Home Assistant restart
clears it). There is never anything meaningful to carry across a restart,
since a restart also stops any in-flight watchdog run.

```mermaid
sequenceDiagram
    participant U as Automation, person, ...
    participant HA as Home Assistant bus
    participant AC as Action Control
    U->>HA: light.turn_on
    HA-->>AC: call_service event
    AC->>AC: Unknown context — watch this entity
    Note over AC: The light stays off: verification fails
    AC->>AC: Create and remember a Context
    AC->>HA: light.turn_on (retry, carrying that Context)
    HA-->>AC: call_service event
    AC->>AC: Known context — ignored, no new run
```

## Configuring rules

Everything is configured from the integration's **Configure** button
(Settings → Devices & services → Action Control). The menu offers:

| Menu entry | What it does |
|---|---|
| Add a rule | Wizard: inclusion → services → behavior → the settings those choices need, ending on the rule menu. |
| Edit a rule | Straight to the rule menu, pre-filled with the selected rule. |
| Delete a rule | Asks for confirmation, then removes the rule and its sensor. |
| Global settings | Master switch and default values, see [Global settings](#global-settings). |

The wizard only asks for what a rule actually uses: you tick the
capabilities you want on the **Behavior** step, and the following
steps show the matching settings — nothing else. A rule that just retries
a command is four short steps; escalation and its verification only add
steps when you ask for them.

The last screen is the **rule menu**: one button per section, each with a
one-line summary of what it holds, plus *Save the rule*. Click a section,
correct it, and you are back on the menu — that is how you go back to
something. Nothing is written until you save, so closing the dialog
abandons the rule.

Editing an existing rule opens that menu directly, so changing one field no
longer means walking every form again.

Home Assistant's flow engine has no back navigation of its own, and an
integration cannot put a button on a form — a menu is the only thing the
interface renders as clickable buttons. Hence this shape.

```mermaid
flowchart TD
    N["Add a rule"] --> A
    A["Inclusion<br/>name, domains, filters"] --> A2{"Exclusions ticked?"}
    A2 -->|no| B["Services"]
    A2 -->|yes| A3["Exclusion<br/>entities, devices, patterns"]
    A3 --> B
    B --> C["Behavior<br/>mode, escalation, logging, notifications"]
    C --> D{"Verification mode"}
    D -->|Delay| E["Verification<br/>+ delay before the first check"]
    D -->|Movement| F["Verification<br/>+ attribute to watch, timeout"]
    E --> G{"Escalation ticked?"}
    F --> G
    G -->|no| Z
    G -->|yes| H["Recovery<br/>action, cooldown, replay delay"]
    H --> I{"Verify the recovery action?"}
    I -->|no| Z
    I -->|yes| J["Recovery check<br/>entity, expected state, delay"]
    J --> Z
    Z["Rule menu<br/>one button per section + Save"] -.->|reopen a section| A
    Z --> S["Saved"]
    ED["Edit a rule"] --> Z
```

Only one instance of the integration is needed — a second setup attempt is
aborted on purpose. Saving any change reloads the integration so the
sensors follow the rule list; that reload also cancels any check still in
flight and resets the status sensors to `idle`.

## Rule reference

### Inclusion

| Field | Description |
|---|---|
| Name | Label shown on the rule's status sensor and in notifications. |
| Rule enabled | Off pauses the rule without deleting it — its sensor stays, nothing is watched. Paused rules are prefixed with ⏸ in the rule pickers. |
| Domains | One or more domains this rule watches (e.g. `light`, `switch`, `cover`). Required. The picker lists the domains currently present in your instance, translated, and also accepts a domain typed by hand. |
| Services | Services within those domains to watch (e.g. `turn_on`). Suggestions cover every service of the chosen domains. Leave empty to watch every service in those domains. |
| Entity ID pattern | Optional glob pattern (e.g. `cover.volet_*`) the `entity_id` must match. Case-sensitive. |
| Friendly name pattern | Optional glob pattern matched against the entity's own name or the name shown in the UI (device name included), case-insensitively. |
| Areas / Labels / Devices | Optional filters — an entity matches if it (or its device) belongs to one of the selected areas/labels/devices. |
| Exclude some entities or devices | Off skips the **Exclusion** section entirely; unticking it on an existing rule also clears what that rule excluded. |

Filters are combined with AND: an entity must satisfy every filter that is
set. A rule with no pattern/area/label/device filter at all matches every
entity in scope for its domain(s)/service(s) — e.g. "watch every light".

### Exclusion

Shown only when *Exclude some entities or devices* is ticked on the
**Inclusion** step. Exclusions win over every filter above, which is what
lets a rule cover a whole domain minus a handful of entities.

| Field | Description |
|---|---|
| Entities to exclude | Pick them from a list, restricted to the rule's domains. This is the direct, readable way to drop a specific entity. |
| Devices to exclude | Drops **every** entity that device exposes. For "never watch anything on this device" — a gateway you know is unreliable, say. |
| Entity ID patterns to exclude | Glob patterns (e.g. `light.salon_multiprise_*`), for the wider cases. Add as many as you need — entities that duplicate one another rarely share a single prefix. |

The case this exists for is a switch also exposed as a light (Home
Assistant's *change device type*), watched and retried twice for a single
command. **Exclude the duplicate entity, not its device**: `switch_as_x`
attaches the derived `light.x` to the same device as `switch.x`, so a
device exclusion would drop both and leave the rule watching nothing.

### Behavior

The step that decides which of the other sections you'll be asked to fill in.

| Field | Description | Default |
|---|---|---|
| How to verify the command | **Delay** — wait, then compare state and attributes. **Movement** — wait for an attribute to actually start changing, for things that travel (covers). The choice decides which fields the verification step asks for. | Delay (Movement for `cover`) |
| Run a recovery action when it keeps failing | Off skips the recovery-action steps entirely. | off |
| Log a summary for this rule at info level | When on, every entity's final outcome (ok/escalated/failed) for this rule is also logged at `info` level — entity, outcome, response time, attempt count — visible without enabling debug logging. Off by default; the full step-by-step trace is still only in the debug log. | off |
| Notify via a persistent notification | Creates a `persistent_notification` titled `Action Control: <rule name>` on final failure. | on |
| Also notify via this notify service | Also calls this `notify.*` service on final failure, with the same title and message. | — |
| Persistent notification at every retry | Creates a `persistent_notification` each time the command is retried (and when it is replayed after the recovery action), giving the attempt number and the total number of retries for that entity. One notification per rule and entity, updated in place until you dismiss it. Retries are counted whether or not this is on — see `retry_count` on the status sensor. | off |

### Verification

| Field | Description | Default (range) |
|---|---|---|
| Delay before the first check | Seconds to wait after the command before the first comparison. **Delay mode only.** | 2 (0–120) |
| Attributes to check | Attributes compared in addition to the state (e.g. `brightness`, `rgb_color`). Only those actually present in the service call are compared. | none |
| Tolerances | `attr:value, attr2:value2` — per-attribute numeric tolerance. List attributes (like `rgb_color`) apply the tolerance element by element. Entries that can't be parsed are ignored. | none (exact match) |
| Number of retries | How many times to re-issue the command if verification fails. | 2 (0–10) |
| Delay between retries | Seconds between each retry (delay mode only). | 2 (0–600) |
| Delay growth between retries | How the delay between retries grows: `constant` (same delay every time), `linear` (delay × attempt number), or `exponential` (delay doubles each time, capped at 3600 s). Only affects delay mode — movement mode has no delay between retries to begin with. | constant |
| Attribute to watch | The attribute movement mode watches (e.g. `current_position`). **Movement mode only**, and required — the step won't move on without it. | — |
| Timeout waiting for the change | Seconds to wait for that attribute to change before considering it a failure. **Movement mode only.** | 45 (1–600) |

When a rule targets exactly one domain with a built-in preset, sensible
defaults are pre-filled automatically:

| Domain | Pre-filled defaults |
|---|---|
| `light` | Attributes `brightness`, `rgb_color`, `color_temp_kelvin`, `xy_color`, with tolerances `5`, `5`, `100`, `0.01`. |
| `switch` | State only, no attribute. |
| `cover` | Movement mode on `current_position`, 45 s timeout. |
| `fan` | Attribute `percentage`, tolerance `5`. |
| `humidifier` | Attribute `humidity`, tolerance `5`. |
| `vacuum`, `media_player`, `siren` | State only, no attribute — their expected state already comes from the service called (see the table below). |

Any other domain — or a rule targeting several domains at once — starts
from a plain state-only check that you can refine with the fields above.

### Recovery

Only asked for when *Run a recovery action* is ticked.

| Field | Description | Default (range) |
|---|---|---|
| Escalation action | Any Home Assistant action sequence (service call, script, ...) — the same action editor as in automations. An action that fails is logged and does not break the run. | — |
| Minimum time between two escalations | Cooldown before the same rule may escalate again, in seconds. Counted from the moment the action has run, and shared by every entity of the rule. | 300 (0–86400) |
| Delay after escalation before replaying the command | Seconds to wait after the escalation action before replaying the original command. | 90 (0–3600) |
| Verify the recovery action worked | Adds one more step to check the recovery action actually took effect, instead of assuming it did. | off |

The cooldown is armed *before* the recovery action runs, and it survives a
restart, so entities failing at the same moment cannot fire the action
several times over: they wait for the one under way, then each replays its
own command. An entity failing once it is over, during the cooldown, is
reported as `failed`. Escalation enabled without a configured action does
nothing and is logged as a warning.

### Recovery check

Only asked for when *Verify the recovery action worked* is ticked.

| Field | Description | Default (range) |
|---|---|---|
| Entity to verify after the recovery action | The entity whose state proves the recovery action worked. Required. | — |
| State it should reach | The state that entity must reach (e.g. `on`). Required. | — |
| Delay before checking it | Seconds to wait before the first check. | 5 (0–600) |

The recovery action is re-run (up to "Number of retries" times, with the
same delay-growth setting as the regular retries) until that entity reaches
the expected state, before the original command gets replayed. This is for
recovery actions that can fail too — a gateway restart switch that doesn't
always take on the first try, for instance. If it's still not confirmed
after all retries, the original command is replayed anyway (a warning is
logged), exactly as if no check had been configured.

The failure notification is sent right after the replay, without waiting
again: it describes the state observed at that moment, and mentions that a
recovery action was triggered. It carries a stable notification id per
(rule, entity), so a repeated failure replaces its notification instead of
stacking a new one. The replay itself is not re-verified — if it works, the
next status update comes from the next command on that entity.

### Global settings

| Field | Description | Default (range) |
|---|---|---|
| Action Control enabled | Master switch. When off, `call_service` events are ignored: no check, no retry, no notification. Rules keep their configuration. | on |
| Default number of retries for new rules | Pre-fills the retry field of a **new** rule. Existing rules keep their own value. | 2 (0–10) |
| Default delay between retries for new rules | Same, for the delay between retries. | 2 (0–600) |

## What gets compared

**Expected state.** It is derived from the service being called:

| Service | Expected state(s) |
|---|---|
| `turn_on` / `turn_off`, on/off domains only | `on` / `off` |
| `toggle`, on/off domains only | the opposite of the state at the moment of the call |
| `cover.open_cover`, `valve.open_valve` | `open` or `opening` |
| `cover.close_cover`, `valve.close_valve` | `closed` or `closing` |
| `cover.toggle`, `valve.toggle` | `closed`/`closing` if it was open, `open`/`opening` otherwise |
| `lock.lock` / `lock.unlock` / `lock.open` | `locked`/`locking`, `unlocked`/`unlocking`, `open`/`opening`/`unlocked` |
| `vacuum.start` / `clean_spot` | `cleaning` |
| `vacuum.pause` | `paused` |
| `vacuum.stop` | `idle` |
| `vacuum.return_to_base` | `returning` or `docked` |
| `media_player.turn_on` | `on`, `idle`, `playing`, `paused` or `buffering` (deliberately permissive: a player can skip straight from "turning on" to any of these) |
| `media_player.turn_off` | `off` or `standby` |
| `media_player.media_play` | `playing` or `buffering` |
| `media_player.media_pause` | `paused` |
| `media_player.media_stop` | `idle` |
| `climate.set_temperature` / `set_humidity`, `humidifier.set_humidity` outside the entity's own range | none — see below |
| `siren.turn_on` with a `duration` | none — see below |
| any other service | none — only the attributes are compared |

The on/off domains are `light`, `switch`, `fan`, `siren`, `input_boolean`,
`humidifier`, `remote` and `automation`. Anything else — `climate`,
`media_player`, `water_heater`, ... — gets no expected state from a bare
`turn_on`/`toggle`, because "on" is not what those entities report; the
specific services listed above are modeled individually instead. States
that mean "on its way" (`opening`, `closing`, `locking`, ...) are accepted:
that is what movement mode is for. `media_player.media_play_pause` and
`vacuum.stop`'s exact target state aren't defined by Home Assistant's core
itself, so they're left unmodeled/best-effort respectively — see [Known
limitations](#known-limitations).

**Climate, humidifier: a value outside the entity's own range is rejected,
not clamped.** Unlike a light's color temperature (which the bulb's own
driver silently clips to what it can show), Home Assistant's `climate`/
`humidifier` components validate `set_temperature`/`set_humidity` against
the entity's `min_temp`/`max_temp`/`min_humidity`/`max_humidity` **before**
the entity ever sees the call — outside that range, nothing changes at all.
Such a call is excluded from verification entirely (no expected state, no
attributes, so it resolves immediately with no retry), the same way a
light's `flash` is. The comparison that decides whether a value is in range
does not convert units, so an entity reporting its range in a unit other
than the one `hass.config` uses can be compared against the wrong bound.

**Sirens: a `duration` is never verified.** `siren.turn_on` with a
`duration` makes the siren turn itself back off once that time elapses —
structurally the same as a light's `flash`. A `duration` call is excluded
from verification entirely, which also means it is never replayed: a
retried `turn_on` would otherwise re-arm the siren.

**Expected attributes.** An attribute listed in *Attributes to check* is
only compared if the service call actually carried it: `light.turn_on`
without `brightness` does not check the brightness, even when `brightness`
is in the list. Two aliases handle service-data keys that differ from the
state attribute name:

- `cover.set_cover_position`, `valve.set_valve_position`: `position` →
  `current_position`
- `cover.set_cover_tilt_position`: `tilt_position` → `current_tilt_position`
- `light.turn_on`: `brightness_pct` → `brightness` (converted to 0–255) and
  `kelvin` or the legacy mireds `color_temp` → `color_temp_kelvin`; an
  explicit `brightness`/`color_temp_kelvin` in the call wins over the
  others. The legacy `color_temp` key only matters on a Home Assistant core
  old enough to still accept it (it was removed from `light.turn_on`'s
  schema in 2026.1) — on a current core the mapping is simply never
  reached.

For lights, the expectation follows what Home Assistant actually does with
the call rather than its raw data:

- `brightness: 0` (or `brightness_pct: 0`) turns the light **off**, so
  `off` is expected.
- A color temperature outside the light's range is expected at the nearest
  end of it (`min_color_temp_kelvin` / `max_color_temp_kelvin`).
- What the light cannot do is not compared: colors on a light with no
  color mode, brightness on an on/off-only light. A color temperature on a
  light with no `color_temp` mode is emulated in color by Home Assistant,
  and compared as that color.
- **Colors are compared as a chromaticity**, `xy_color`, whichever form the
  call used (`rgb_color`, `hs_color`, `xy_color`, `color_name`,
  `rgbw_color`, `rgbww_color`) and whichever of these the rule lists. A
  bulb that is not driven in RGB never echoes `rgb_color` back: it stores
  xy or hue/saturation, clips the color to its gamut, and Home Assistant
  recomputes `rgb_color` from that at full intensity — pure red on a Hue
  bulb comes back as `[255, 43, 0]`. The expected point is computed the way
  Home Assistant converts the request for that light. Only a light that
  works in RGB is compared on `rgb_color`.
- A `flash` blinks the light and leaves it as it was: nothing is checked.
  An `effect` is the same: it can change brightness and color however it
  likes, so nothing is checked either.
- Dimming down with a negative `brightness_step` / `brightness_step_pct`
  may end at zero, which turns the light off: both `on` and `off` are
  accepted.
- A `transition` in the call is added to `check_delay`, and to each retry
  delay: a light still fading is not a failure, and retrying would only
  restart the fade.
- **A light group's own color is never compared.** A group's color/color
  temperature is a mean across whichever members happen to be on and
  report it, with the group's own color mode picked by a majority vote
  among them — neither is predictable from a single bulb's math. State and
  brightness (forwarded to every member as-is) are unaffected.

Whatever the domain, a call that turns something **off** expects no
attributes: a light that is off has no brightness to compare.

**Comparison rules.**

- Numbers: match when `|expected − actual| ≤ tolerance` (tolerance `0`
  unless configured).
- A number written as text in the call (`brightness: "200"`) is compared as
  a number.
- A fan's `percentage` also matches the speed just below or just above the
  request when the fan has no such speed: 50 % sent to a three-speed fan
  lands on 33 or 66 depending on its integration (`percentage_step` tells
  which speeds exist).
- Lists/tuples (`rgb_color`, `hs_color`, ...): compared element by element
  with the same tolerance; different lengths never match.
- `xy_color` is compared by distance, and never more strictly than
  **0.06**: a bulb moves a color outside its gamut to the nearest point it
  can show — up to 0.047 for a saturated green on the usual Zigbee/Hue
  gamut — while colors one would call different are at least 0.09 apart
  (blue/purple 0.09, red/orange 0.12). A larger configured tolerance wins.
- `rgb_color` matches either as reported or at full intensity: RGB lights
  report one or the other.
- Text, booleans, anything else: exact match.
- An attribute expected to be `None` always counts as satisfied; an entity
  with no state at all is always a mismatch.

**Domains with nothing meaningful to compare** (scenes, and any domain/
service combination not listed above with no attributes configured either)
get an expected state of `None` and no expected attributes. The early-exit
check on such a rule is then trivially satisfied — it resolves immediately,
with no delay and no retry, the first time it runs. This is intentional: a
scene's own state is a last-activated timestamp, not a target to reach, so
there is nothing to verify beyond the call having been accepted. A `scene`
preset (empty, like `switch`) exists mainly to make this explicit rather
than an implicit side effect.

## Status sensor

Each rule gets one diagnostic sensor named after the rule, grouped under a
single *Action Control* service device. Its state is the last known
outcome:

| State | Meaning |
|---|---|
| `idle` | No check has run yet (also the state right after a reload), or the last one was cancelled by a newer command. |
| `ok` | Last check succeeded — immediately, or after a retry. |
| `retrying` | A check is in progress and the command is being re-issued. |
| `escalated` | Verification failed and the escalation action was run. |
| `failed` | Verification failed (no escalation, or still in cooldown). |

The state labels are translated (English/French), as are the notification
texts. Attributes: `entity_id`, `expected_state`, `expected_attributes`,
`actual_state`, `actual_attributes`, `attempt`, `mismatches`,
`last_checked` (UTC, ISO 8601), `response_duration` (seconds elapsed since
the command was issued, measured from the moment the `call_service` event
fired to the current status — keeps growing while `retrying`, settles once
the rule resolves), `retry_count` (retries this rule has issued, all
entities together) and `retry_counts` (the same, per entity). The retry
counter survives restarts and only goes back to zero through the
`reset_retry_count` service.

The sensor reflects the rule's **latest** run. When one command targets
several entities, they are all watched, but the sensor keeps the last
update only — the debug log holds the full per-entity picture.

## Services

| Service | Purpose |
|---|---|
| `action_control.run_rule` | Test a rule on demand: re-issues a service call on a chosen entity and lets the rule verify it, exactly as if that call had happened normally. Fields: the rule (pick its status sensor), the entity to test, and optional service data — include a `service` key in it to use something other than the rule's first configured service. |
| `action_control.reset_escalation_cooldown` | Clears a rule's escalation cooldown so it can escalate again immediately, instead of waiting out the configured delay. |
| `action_control.reset_retry_count` | Resets a rule's retry counter (`retry_count` on its status sensor) to zero. |

All three take the rule's status sensor as the way to select it, so no rule id
needs to be typed in by hand.

## Diagnostics and repairs

The integration's entry supports Home Assistant's built-in diagnostics
download (rules, global settings, and current statuses, with anything that
looks like a token/password/API key/webhook id redacted) — useful when
filing a bug report.

If a rule targets an area, label, or device that has since been deleted, a
repair issue is raised on reload pointing at the rule by name; it clears
itself once the rule is fixed or the stale target is removed.

## Recipes

### Light watchdog

- Domains: `light`
- Services: `turn_on`, `turn_off`, `toggle` (or leave empty for all)
- Attributes to check: `brightness`, `rgb_color` (pre-filled by default)
- Retries: 2, delay 2 s

Verifies that the requested brightness/color were actually applied, with
tolerance, and retries on mismatch.

### Cover / gateway-restart watchdog

- Domains: `cover`
- Entity ID pattern: `cover.volet_*`
- How to verify the command: **Movement**, attribute `current_position`,
  timeout 45 s
- Run a recovery action: **on** — action = `switch.turn_on` on your
  gateway's restart switch, cooldown 300 s, replay delay 90 s
- Verify the recovery action worked: **on** — entity =
  `switch.gateway_restart`, state `on`, delay 5 s

Waits for a cover to actually start moving; if it doesn't after the
retries, turns on the gateway's restart switch, confirms the switch really
came back on (re-running the restart if it didn't), waits, then replays the
original command.

### Exact cover position

- Domains: `cover`
- Services: `set_cover_position`
- How to verify the command: **Delay**
- Attributes to check: `current_position`
- Tolerances: `current_position:2`
- Delay before the first check: 30 s (long enough for the cover to travel)

Verifies that a cover reached the position that was requested, ±2 %. The
`position` key of the service call is matched against the
`current_position` attribute automatically.

### Thermostat setpoint

- Domains: `climate`
- Services: `set_temperature`
- Attributes to check: `temperature`
- Tolerances: `temperature:0.2`
- Delay before the first check: 5 s

Catches setpoints silently dropped by a flaky radio link. A setpoint
outside the thermostat's own `min_temp`/`max_temp` is excluded from
verification rather than failing — Home Assistant rejects it before the
entity ever sees it, so there is nothing a retry could fix.

### Humidifier setpoint

- Domains: `humidifier`
- Services: `set_humidity`
- Attributes to check: `humidity`
- Tolerances: `humidity:5`
- Delay before the first check: 5 s

Same idea as the thermostat recipe: a `set_humidity` outside the entity's
own `min_humidity`/`max_humidity` is excluded rather than failing.

### Vacuum watchdog

- Domains: `vacuum`
- Services: `start`, `return_to_base` (or leave empty for all)
- Retries: 2, delay 5 s

Verifies that `start` actually reaches `cleaning` and `return_to_base`
reaches `returning`/`docked`, catching a robot that silently stays put.

### Fan speed watchdog

- Domains: `fan`
- Services: `set_percentage`
- Attributes to check: `percentage` (pre-filled by default)
- Tolerances: `percentage:5`

Verifies the requested speed was actually applied. `increase_speed`/
`decrease_speed` are relative (no absolute percentage in the call) and are
never verified, by design — there is nothing for them to be wrong about.

### Scene activation

- Domains: `scene`
- Services: `turn_on` (or leave empty)

There is nothing to verify (a scene's state is a timestamp, not a target),
so the rule resolves immediately with no delay and no retry. Configuring
it at all is mostly useful for the response-time metric it still records
(`response_duration` on the sensor, and the info-level log if enabled),
which doubles as confirmation that the `scene.turn_on` call itself went
through.

## Debug logging

Nothing needs a restart to try this: Developer tools → Actions → call
`logger.set_level` with:

```yaml
custom_components.action_control: debug
```

For a persistent setting, add this to `configuration.yaml` and fully
restart Home Assistant:

```yaml
logger:
  logs:
    custom_components.action_control: debug
```

At debug level you'll see which rules a service call matched, which
entities got watched and with what expected state/attributes, each
check/retry attempt with its mismatches, escalation and replay, ignored
self-issued calls, and outgoing notifications.

### What you get without enabling debug

These are always logged, no configuration needed:

| Level | When |
|---|---|
| `warning` | A rule's verification finally failed (with the mismatches). |
| `warning` | The escalation-check entity never reached its expected state. |
| `warning` | Escalation is enabled on a rule but no action is configured. |
| `error` | A command, escalation action or notification raised — logged with its traceback, without breaking the run. |

### The per-rule summary (`info`)

Ticking *Log a summary … at info level* on a rule's **Behavior**
step adds one `info` line per entity, each time that rule resolves:

```
Rule 'Lights watchdog': light.kitchen -> ok in 0.42s (0 attempt(s))
```

One line per entity and per outcome (`ok`, `escalated`, `failed`) — not one
per retry. It's the way to follow response times without turning on debug
for the whole component.

> **You will not see these lines in Settings → System → Logs.** That panel
> only shows `warning` and above. Click **Load full logs** there, or open
> `config/home-assistant.log` directly, and search for `Rule '`. This trips
> people up: the feature looks broken when it is only hidden.

If you'd rather not read logs at all, the same response time is available
as the `response_duration` attribute of the rule's status sensor.

Note that a run which gets **superseded** — a newer command for the same
entity arrives while a check is still in flight — stops without a final
line. The newer run logs its own outcome instead.

### When a rule never triggers

1. Check the master switch in *Global settings*.
2. Find the `call_service ...` debug line and compare the domain in it
   with your rule's domains: a rule only reacts to calls whose **domain**
   is in its list. `homeassistant.turn_on`/`turn_off`/`toggle` and scenes
   are fine: Home Assistant forwards them to each entity's own domain
   (`light.turn_on`, ...), and that forwarded call is the one to look for.
3. `... resolved to no entities` means the call carried no resolvable
   target; `has no state, nothing to watch` means the entity does not exist
   in Home Assistant (a disabled entity never gets watched either).
4. No `watching ...` line for your entity means one of the rule's filters
   (pattern, area, label, device) rejected it.
5. `Ignoring self-issued call_service event` means the call came from
   Action Control itself — that's the anti-loop protection doing its job.

### When a rule reports a failure that isn't one

If the mismatch shows the *opposite* of what was asked — expected `on`,
actual `off`, with the attributes at `None` — the entity was almost
certainly commanded again before the check finished, rather than failing to
apply the command.

A newer command cancels the check in flight whenever it reaches Home
Assistant as a service call — from the UI, an automation, a script, a
scene or `homeassistant.turn_off` alike. What it cannot see is a command
that never goes through Home Assistant: a **physical switch**, or a remote
**bound directly** to the device (Zigbee groups/bindings). For those, raise
`check_delay` so the dust settles before the comparison, or exclude the
entity from the rule.

If the mismatch is the opposite state and the light *did* end up obeying,
just late, it answered after the whole check window —
`check_delay + retries × retry_delay`, 6 seconds by default. Cloud lights
and busy Zigbee meshes can take longer: raise `check_delay`.

If the mismatch is not the opposite state but an attribute slightly off,
widen that attribute's tolerance, or take it out of *Attributes to check*:
what a bulb reports back is its own rendering of the request, and some
round it more than others — some refuse to go below a minimum brightness,
for instance.

## Known limitations

- **Notification texts ship in English and French only**, picked from the
  Home Assistant language, English for anything else.
- **One status sensor per rule**, so a command targeting many entities at
  once only leaves the last outcome on the sensor.
- **Editing rules reloads the integration**, which cancels in-flight
  checks and resets the sensors to `idle`.
- **A recovery action already running is not interrupted** by a newer
  command on the same entity: it finishes in the background while the new
  command is being checked. The old command is not replayed after it.
- **Only commands issued as service calls are seen.** A physical switch
  press, or a remote bound straight to the bulb, is invisible — the entity
  moves, the check knows nothing about it, and reports the mismatch as a
  failure. See [When a rule reports a failure that isn't
  one](#when-a-rule-reports-a-failure-that-isnt-one).
- **The post-escalation replay is not verified**; it is the last action of
  the run.
- **`vacuum.stop`'s expected state (`idle`) is a best-effort guess**: Home
  Assistant's core does not mandate what a vacuum reports after `stop`, so
  an integration that lands elsewhere will read as a failure.
  `media_player.media_play_pause` is left entirely unmodeled for the same
  reason — there's no single "right" answer to validate against.
- **Climate/humidifier range checking does not convert units.** A setpoint
  is compared against the entity's own `min_temp`/`max_temp`/
  `min_humidity`/`max_humidity` as reported, without replicating Home
  Assistant's unit conversion for an entity using a different unit than
  `hass.config`.
