"""Per-(rule, entity) orchestration: early-exit, verify, retry, escalate, replay.

Two modes share the same retry/escalation tail: a delayed snapshot comparison
for anything with a settled state, and a "wait for the attribute to actually
start changing" mode for things that travel, like covers.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.script import Script, async_validate_actions_config

from . import comparator, messages
from .const import (
    DEFAULT_CHANGE_TOLERANCE,
    DOMAIN,
    MAX_RETRY_DELAY,
    RETRY_BACKOFF_EXPONENTIAL,
    RETRY_BACKOFF_LINEAR,
)
from .domain_defaults import TOGGLE_OPEN_CLOSE_DOMAINS
from .models import ComparisonResult, Mismatch, Rule, RuleRunStatus, RuleStatus

if TYPE_CHECKING:
    from .coordinator import ActionControlEngine

_LOGGER = logging.getLogger(__name__)

_TARGET_KEYS = {"entity_id", "device_id", "area_id", "label_id", "floor_id"}


def _strip_target_keys(service_data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in service_data.items() if k not in _TARGET_KEYS}


def _transition_seconds(service_data: dict[str, Any]) -> float:
    """How long the call itself asked the change to take (light transitions).

    Checking before it is over compares a light still fading, and the retry
    that follows restarts the fade -- a slow transition could then never pass.
    """
    try:
        return max(float(service_data.get("transition") or 0), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _compute_retry_delay(base_delay: float, backoff: str, attempt: int) -> float:
    """Delay before the next retry, given the backoff mode and attempt number.

    `attempt` is 1 for the first retry. `constant` (the default) reproduces
    the original fixed-delay behavior exactly. Growth is capped so a high
    retry count combined with exponential backoff can't produce an
    absurdly long wait.
    """
    if backoff == RETRY_BACKOFF_LINEAR:
        delay = base_delay * attempt
    elif backoff == RETRY_BACKOFF_EXPONENTIAL:
        delay = base_delay * (2 ** (attempt - 1))
    else:
        delay = base_delay
    return min(delay, MAX_RETRY_DELAY)


def _attribute_is_tracked(state: State | None, attribute: str) -> bool:
    """Whether an entity has ever reported `attribute` at all.

    Home Assistant entities only add an attribute key when there is a real
    value to report: a cover with no position feedback never has
    current_position in its attributes, not even as None. Waiting for it to
    "change" from an always-absent value can never succeed.
    """
    return state is not None and attribute in state.attributes


def attributes_to_check(rule: Rule, state: State | None) -> list[str]:
    """The rule's attributes, plus the one movement mode watches.

    A call that only sets that attribute (set_cover_position) implies no
    state: with nothing expected it would pass without being verified.
    """
    attribute = rule.change_attribute
    if (
        rule.wait_for_change
        and attribute
        and attribute not in rule.attributes_to_check
        and _attribute_is_tracked(state, attribute)
    ):
        return [*rule.attributes_to_check, attribute]
    return rule.attributes_to_check


def _tolerances(rule: Rule) -> dict[str, float]:
    if rule.wait_for_change and rule.change_attribute:
        return {rule.change_attribute: DEFAULT_CHANGE_TOLERANCE, **rule.tolerances}
    return rule.tolerances


async def _wait_for_attribute_change(
    hass: HomeAssistant, entity_id: str, attribute: str, baseline: Any, timeout: float
) -> bool:
    """Wait until `attribute` differs from `baseline`. Return False on timeout.

    The attribute going away is not a change: an entity turning unavailable
    loses all of them, and that is a failure rather than a movement.
    """
    changed = asyncio.Event()

    def _has_changed(state: State | None) -> bool:
        value = state.attributes.get(attribute) if state is not None else None
        return value is not None and value != baseline

    # Without @callback Home Assistant runs this in a worker thread, from
    # where an asyncio.Event must not be set.
    @callback
    def _on_change(event: Event) -> None:
        if _has_changed(event.data.get("new_state")):
            changed.set()

    unsub = async_track_state_change_event(hass, [entity_id], _on_change)
    try:
        # A retry can move the entity before this starts listening.
        if _has_changed(hass.states.get(entity_id)):
            return True
        await asyncio.wait_for(changed.wait(), timeout=timeout)
        return True
    except TimeoutError:
        return False
    finally:
        unsub()


async def _safe_call(
    action: Callable[[], Awaitable[None]], log_msg: str, *log_args: Any
) -> bool:
    """Run a fire-and-forget action; a failure must not kill the watchdog run."""
    try:
        await action()
    except Exception:  # noqa: BLE001 - downstream integrations/user actions may raise anything
        _LOGGER.exception(log_msg, *log_args)
        return False
    return True


# Relative or one-off: replaying them would step the brightness again, or
# blink the light again, instead of asking for the same result.
_NOT_REPLAYED = {"brightness_step", "brightness_step_pct", "flash"}


def _reissued_call(
    domain: str, service: str, service_data: dict[str, Any], expected_state: Any
) -> tuple[str, dict[str, Any]]:
    """The call that asks again for the expected result.

    A toggle is replayed as the explicit service it was meant to be: replayed
    as a toggle, it flips whatever the entity is now -- turning off a light
    that is on and only has the wrong brightness.
    """
    data = {k: v for k, v in _strip_target_keys(service_data).items() if k not in _NOT_REPLAYED}
    if service != "toggle" or not expected_state:
        return service, data
    states = {expected_state} if isinstance(expected_state, str) else set(expected_state)
    if domain in TOGGLE_OPEN_CLOSE_DOMAINS:
        _, when_open, when_closed = TOGGLE_OPEN_CLOSE_DOMAINS[domain]
        if states == when_closed:
            return f"open_{domain}", {}
        if states == when_open:
            return f"close_{domain}", {}
    elif states == {"on"}:
        return "turn_on", data
    elif states == {"off"}:
        # turn_off takes no brightness or color: only a transition survives.
        return "turn_off", {k: v for k, v in data.items() if k == "transition"}
    return service, data


async def _reissue_command(
    engine: ActionControlEngine,
    domain: str,
    service: str,
    entity_id: str,
    service_data: dict[str, Any],
    expected_state: Any = None,
) -> bool:
    service, data = _reissued_call(domain, service, service_data, expected_state)
    ctx = engine.contexts.new_context()
    return await _safe_call(
        lambda: engine.hass.services.async_call(
            domain, service, data, target={"entity_id": entity_id}, context=ctx
        ),
        "Action Control: re-issuing %s.%s on %s failed",
        domain,
        service,
        entity_id,
    )


async def _run_escalation(
    engine: ActionControlEngine, hass: HomeAssistant, rule: Rule
) -> bool:
    if not rule.escalation_action:
        return False

    async def _run() -> None:
        validated = await async_validate_actions_config(hass, rule.escalation_action)
        script = Script(hass, validated, f"{DOMAIN}_{rule.rule_id}_escalation", DOMAIN)
        # Held for as long as the action runs: one that waits several minutes
        # before switching a gateway back on must not have that call taken for
        # the user's.
        with engine.contexts.hold() as ctx:
            await script.async_run(context=ctx)

    # Shielded: a newer command cancels the run that started the recovery
    # action, but stopping that action halfway -- a gateway switched off and
    # never back on -- would leave things worse than letting it finish.
    return await asyncio.shield(
        hass.async_create_task(
            _safe_call(
                _run, "Action Control: escalation action for rule '%s' failed", rule.name
            ),
            f"{DOMAIN}_{rule.rule_id}_escalation",
        )
    )


def _escalation_check_ok(hass: HomeAssistant, entity_id: str, expected_state: str) -> bool:
    state = hass.states.get(entity_id)
    return state is not None and state.state == expected_state


async def _verify_escalation(
    engine: ActionControlEngine, hass: HomeAssistant, rule: Rule
) -> None:
    """Confirm the escalation action worked, re-running it if it didn't.

    Never blocks the replay that follows: a failure here is logged, not
    raised, so the original command still gets replayed as a last resort.
    """
    await asyncio.sleep(rule.escalation_check_delay)
    ok = _escalation_check_ok(hass, rule.escalation_check_entity_id, rule.escalation_check_state)
    attempt = 0
    while not ok and attempt < rule.retries:
        attempt += 1
        _LOGGER.debug(
            "Rule '%s': escalation target %s not yet '%s', retry %s/%s",
            rule.name,
            rule.escalation_check_entity_id,
            rule.escalation_check_state,
            attempt,
            rule.retries,
        )
        await _run_escalation(engine, hass, rule)
        await asyncio.sleep(_compute_retry_delay(rule.retry_delay, rule.retry_backoff, attempt))
        ok = _escalation_check_ok(
            hass, rule.escalation_check_entity_id, rule.escalation_check_state
        )
    if ok:
        _LOGGER.debug("Rule '%s': escalation action verified OK", rule.name)
    else:
        _LOGGER.warning(
            "Rule '%s': escalation target %s never reached '%s' after %s attempt(s)",
            rule.name,
            rule.escalation_check_entity_id,
            rule.escalation_check_state,
            attempt,
        )


@dataclass(slots=True, eq=False)
class Recovery:
    """A recovery under way, and how many failing entities wait for it."""

    task: asyncio.Task[None]
    waiters: int = 0


async def _recover(engine: ActionControlEngine, hass: HomeAssistant, rule: Rule) -> None:
    """Run the recovery action, verify it, and leave it time to take effect."""
    ran = await _run_escalation(engine, hass, rule)
    # Both halves are needed: rules saved before the state became
    # mandatory can carry an entity with no state to compare it to,
    # and that check could only ever fail -- re-running the recovery
    # action for nothing. Nor is there anything to verify if the
    # action itself never ran.
    if ran and rule.escalation_check_entity_id and rule.escalation_check_state:
        await _verify_escalation(engine, hass, rule)
    await asyncio.sleep(rule.escalation_replay_delay)


async def _join_recovery(
    engine: ActionControlEngine, hass: HomeAssistant, rule: Rule
) -> bool:
    """Wait for the rule's recovery, starting it if needed and allowed.

    Entities failing together share one: the first starts it, the others wait
    for it, and each then replays its own command. Return False when there is
    none under way and the cooldown forbids a new one.
    """
    recovery = engine.recoveries.get(rule.rule_id)
    if recovery is None or recovery.task.done():
        if not engine.escalation_ready(rule.rule_id):
            return False
        # Armed before running the action: entities failing together must
        # not each fire the recovery action.
        engine.arm_escalation_cooldown(rule.rule_id, rule.escalation_cooldown)
        recovery = Recovery(
            hass.async_create_task(
                _recover(engine, hass, rule), f"{DOMAIN}_{rule.rule_id}_recovery"
            )
        )
        engine.recoveries[rule.rule_id] = recovery
    recovery.waiters += 1
    try:
        # Shielded: a newer command for one entity must not take the
        # recovery away from the others.
        await asyncio.shield(recovery.task)
    finally:
        recovery.waiters -= 1
        if not recovery.waiters:
            # Nobody left to replay anything: stop checking and waiting. The
            # action itself, if still running, is left to finish.
            recovery.task.cancel()
            if engine.recoveries.get(rule.rule_id) is recovery:
                del engine.recoveries[rule.rule_id]
    return True


def _format_message(
    hass: HomeAssistant,
    entity_id: str,
    result: ComparisonResult,
    escalated: bool,
) -> str:
    texts = messages.texts_for(hass)
    lines = [messages.render(texts, "failure", entity_id=entity_id)]
    if escalated:
        lines.append(messages.render(texts, "escalated"))
    lines.extend(
        messages.render(
            texts,
            "mismatch_line",
            attribute=mismatch.attribute,
            expected=repr(mismatch.expected),
            actual=repr(mismatch.actual),
        )
        for mismatch in result.mismatches
    )
    return "\n".join(lines)


async def _notify(
    engine: ActionControlEngine, rule: Rule, entity_id: str, message: str
) -> None:
    hass = engine.hass
    ctx = engine.contexts.new_context()
    title = f"Action Control: {rule.name}"
    if rule.notify_persistent:
        await _safe_call(
            lambda: hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    # Stable id: a repeated failure replaces its notification
                    # instead of stacking a new one every single time.
                    "notification_id": f"{DOMAIN}_{rule.rule_id}_{entity_id}",
                },
                context=ctx,
            ),
            "Action Control: persistent notification for rule '%s' failed",
            rule.name,
        )
    if rule.notify_service:
        await _safe_call(
            lambda: hass.services.async_call(
                "notify",
                rule.notify_service,
                {"title": title, "message": message},
                context=ctx,
            ),
            "Action Control: notify.%s for rule '%s' failed",
            rule.notify_service,
            rule.name,
        )


async def _count_retry(
    engine: ActionControlEngine,
    rule: Rule,
    entity_id: str,
    domain: str,
    service: str,
    attempt: int | None,
) -> None:
    """Count a retry of the command and, if asked, notify it.

    `attempt` is None for the replay that follows the recovery action. The
    notification id is stable per (rule, entity): it stays until dismissed,
    and each retry updates it with the new total instead of stacking.
    """
    count = engine.count_retry(rule.rule_id, entity_id)
    if not rule.notify_retry:
        return
    hass = engine.hass
    texts = messages.texts_for(hass)
    lines = [
        messages.render(texts, "retry_replay", entity_id=entity_id, call=f"{domain}.{service}")
        if attempt is None
        else messages.render(
            texts,
            "retry",
            entity_id=entity_id,
            call=f"{domain}.{service}",
            attempt=attempt,
            retries=rule.retries,
        ),
        messages.render(texts, "retry_count", count=count),
    ]
    ctx = engine.contexts.new_context()
    await _safe_call(
        lambda: hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": f"Action Control: {rule.name}",
                "message": "\n".join(lines),
                "notification_id": f"{DOMAIN}_{rule.rule_id}_{entity_id}_retry",
            },
            context=ctx,
        ),
        "Action Control: retry notification for rule '%s' failed",
        rule.name,
    )


async def async_run_watchdog(
    engine: ActionControlEngine,
    rule: Rule,
    entity_id: str,
    domain: str,
    service: str,
    service_data: dict[str, Any],
    expected_state: Any,
    expected_attributes: dict[str, Any],
    run_token: int = 0,
) -> None:
    """Verify a single entity reached the state a service call requested."""
    hass = engine.hass
    # Measured from function entry, before the lock: this reflects the real
    # elapsed time since the command was issued, including any time spent
    # queued behind a still-running check for the same (rule, entity).
    started_at = time.monotonic()
    lock = engine.lock_for(rule.rule_id, entity_id)
    tolerances = _tolerances(rule)

    def _superseded() -> bool:
        """True once a newer command for this entity has been dispatched."""
        return not engine.is_current_run(rule.rule_id, entity_id, run_token)

    # Checked before queueing as well as after: the lock is held for the whole
    # run, sleeps included, so an already-obsolete check would otherwise sit
    # here for as long as the run ahead of it takes -- minutes with the
    # defaults, far longer with escalation and a long replay delay.
    if _superseded():
        _LOGGER.debug(
            "Rule '%s': a newer command for %s superseded this check before it "
            "started, dropping it",
            rule.name,
            entity_id,
        )
        return

    async with lock:
        if _superseded():
            _LOGGER.debug(
                "Rule '%s': a newer command for %s superseded this check, dropping it",
                rule.name,
                entity_id,
            )
            return

        status = RuleRunStatus(
            entity_id=entity_id,
            expected_state=comparator.format_expected_state(expected_state),
            expected_attributes=expected_attributes,
        )

        # Early exit: already satisfied right when the event fired (no-op
        # command, or the target integration already applied it instantly).
        result = comparator.compare(
            expected_state, expected_attributes, tolerances, hass.states.get(entity_id)
        )
        if result.ok:
            _LOGGER.debug(
                "Rule '%s': %s already matches the expected state/attributes, nothing to do",
                rule.name,
                entity_id,
            )
            _publish(
                engine, rule, status, RuleStatus.OK, hass.states.get(entity_id), started_at
            )
            return
        _LOGGER.debug(
            "Rule '%s': %s not yet satisfied (mismatches: %s)",
            rule.name,
            entity_id,
            [(m.attribute, m.expected, m.actual) for m in result.mismatches],
        )

        moved = True
        no_movement_mismatch = None
        movement_mode = (
            rule.wait_for_change
            and rule.change_attribute
            and _attribute_is_tracked(hass.states.get(entity_id), rule.change_attribute)
        )
        if rule.wait_for_change and rule.change_attribute and not movement_mode:
            _LOGGER.debug(
                "Rule '%s': %s never reports %s, falling back to a state-based check",
                rule.name,
                entity_id,
                rule.change_attribute,
            )
        if movement_mode:
            baseline = None
            state = hass.states.get(entity_id)
            if state is not None:
                baseline = state.attributes.get(rule.change_attribute)
            attempt = 0
            _LOGGER.debug(
                "Rule '%s': waiting up to %ss for %s.%s on %s to change (baseline=%r)",
                rule.name,
                rule.change_timeout,
                domain,
                service,
                entity_id,
                baseline,
            )
            moved = await _wait_for_attribute_change(
                hass, entity_id, rule.change_attribute, baseline, rule.change_timeout
            )
            while not moved and attempt < rule.retries:
                if _superseded():
                    _LOGGER.debug(
                        "Rule '%s': newer command for %s, abandoning retries",
                        rule.name,
                        entity_id,
                    )
                    return
                attempt += 1
                status.attempt = attempt
                _LOGGER.debug(
                    "Rule '%s': no movement on %s, retry %s/%s (reissuing %s.%s)",
                    rule.name,
                    entity_id,
                    attempt,
                    rule.retries,
                    domain,
                    service,
                )
                _publish(
                    engine,
                    rule,
                    status,
                    RuleStatus.RETRYING,
                    hass.states.get(entity_id),
                    started_at,
                )
                await _count_retry(engine, rule, entity_id, domain, service, attempt)
                await _reissue_command(
                    engine, domain, service, entity_id, service_data, expected_state
                )
                moved = await _wait_for_attribute_change(
                    hass, entity_id, rule.change_attribute, baseline, rule.change_timeout
                )
            final_state = hass.states.get(entity_id)
            if moved:
                _LOGGER.debug("Rule '%s': %s started moving, verified OK", rule.name, entity_id)
                _publish(engine, rule, status, RuleStatus.OK, final_state, started_at)
                return
            # No movement detected: this is the failure, independent of
            # whether change_attribute happens to be in attributes_to_check
            # (it usually isn't -- the cover preset relies on this check
            # instead of a snapshot tolerance comparison on position).
            current_value = (
                final_state.attributes.get(rule.change_attribute) if final_state else None
            )
            no_movement_mismatch = Mismatch(
                rule.change_attribute,
                messages.render(
                    messages.texts_for(hass), "different_from", baseline=repr(baseline)
                ),
                current_value,
            )
        else:
            transition = _transition_seconds(service_data)
            await asyncio.sleep(rule.check_delay + transition)
            attempt = 0
            final_state = hass.states.get(entity_id)
            result = comparator.compare(
                expected_state, expected_attributes, tolerances, final_state
            )
            while not result.ok and attempt < rule.retries:
                if _superseded():
                    _LOGGER.debug(
                        "Rule '%s': newer command for %s, abandoning retries",
                        rule.name,
                        entity_id,
                    )
                    return
                attempt += 1
                status.attempt = attempt
                _LOGGER.debug(
                    "Rule '%s': %s still not satisfied after %ss (mismatches: %s), "
                    "retry %s/%s (reissuing %s.%s)",
                    rule.name,
                    entity_id,
                    rule.check_delay,
                    [(m.attribute, m.expected, m.actual) for m in result.mismatches],
                    attempt,
                    rule.retries,
                    domain,
                    service,
                )
                _publish(engine, rule, status, RuleStatus.RETRYING, final_state, started_at)
                await _count_retry(engine, rule, entity_id, domain, service, attempt)
                await _reissue_command(
                    engine, domain, service, entity_id, service_data, expected_state
                )
                await asyncio.sleep(
                    _compute_retry_delay(rule.retry_delay, rule.retry_backoff, attempt)
                    + transition
                )
                final_state = hass.states.get(entity_id)
                result = comparator.compare(
                    expected_state, expected_attributes, tolerances, final_state
                )
            if result.ok:
                if attempt:
                    _LOGGER.debug(
                        "Rule '%s': %s verified OK after retry", rule.name, entity_id
                    )
                else:
                    # The entity settled during the plain check_delay wait --
                    # nothing was ever reissued. Logging this as "after
                    # retry" would overcount real retries for anyone
                    # grepping the debug log to see how often they happen.
                    _LOGGER.debug(
                        "Rule '%s': %s verified OK, no retry needed", rule.name, entity_id
                    )
                _publish(engine, rule, status, RuleStatus.OK, final_state, started_at)
                return

        # Both modes converge here, and neither re-checks after its loop ends:
        # a command landing during the last wait would otherwise be reported as
        # a failure -- and could fire the recovery action -- for an order the
        # user has already replaced.
        if _superseded():
            _LOGGER.debug(
                "Rule '%s': newer command for %s, not reporting the outcome of "
                "the superseded check",
                rule.name,
                entity_id,
            )
            return

        # Verification failed after all retries (or no movement detected).
        escalated = False
        can_escalate = rule.escalation_enabled and bool(rule.escalation_action)
        if can_escalate:
            _LOGGER.debug(
                "Rule '%s': retries exhausted for %s, escalating", rule.name, entity_id
            )
            escalated = await _join_recovery(engine, hass, rule)
        if escalated:
            _LOGGER.debug(
                "Rule '%s': replaying %s.%s on %s after escalation",
                rule.name,
                domain,
                service,
                entity_id,
            )
            await _count_retry(engine, rule, entity_id, domain, service, None)
            await _reissue_command(
                engine, domain, service, entity_id, service_data, expected_state
            )
        elif can_escalate:
            _LOGGER.debug(
                "Rule '%s': retries exhausted for %s, escalation still in cooldown",
                rule.name,
                entity_id,
            )
        elif rule.escalation_enabled:
            _LOGGER.warning(
                "Rule '%s': escalation is enabled but no action is configured", rule.name
            )

        final_state = hass.states.get(entity_id)
        result = comparator.compare(
            expected_state, expected_attributes, tolerances, final_state
        )
        if no_movement_mismatch is not None:
            # It says more than "expected 20, actual 100" on the same attribute.
            result.mismatches = [
                m for m in result.mismatches if m.attribute != rule.change_attribute
            ]
            result.mismatches.append(no_movement_mismatch)
            result.ok = False
        texts = messages.texts_for(hass)
        status.actual_state = final_state.state if final_state else None
        status.actual_attributes = dict(final_state.attributes) if final_state else {}
        status.mismatches = [
            messages.render(
                texts,
                "mismatch",
                attribute=m.attribute,
                expected=repr(m.expected),
                actual=repr(m.actual),
            )
            for m in result.mismatches
        ]
        rule_status = RuleStatus.ESCALATED if escalated else RuleStatus.FAILED
        _LOGGER.warning(
            "Rule '%s': %s failed verification (status=%s, mismatches: %s)",
            rule.name,
            entity_id,
            rule_status.value,
            status.mismatches,
        )
        _publish(engine, rule, status, rule_status, final_state, started_at)

        if rule.notify_persistent or rule.notify_service:
            message = _format_message(hass, entity_id, result, escalated)
            _LOGGER.debug("Rule '%s': sending failure notification for %s", rule.name, entity_id)
            await _notify(engine, rule, entity_id, message)


_FINAL_STATUSES = {RuleStatus.OK, RuleStatus.ESCALATED, RuleStatus.FAILED}


def _publish(
    engine: ActionControlEngine,
    rule: Rule,
    status: RuleRunStatus,
    outcome: RuleStatus,
    state: State | None,
    started_at: float,
) -> None:
    status.status = outcome
    status.actual_state = state.state if state else None
    status.actual_attributes = dict(state.attributes) if state else {}
    status.last_checked = datetime.now(UTC).isoformat()
    status.response_duration = time.monotonic() - started_at
    engine.set_status(rule.rule_id, status)

    if rule.log_entity_info and outcome in _FINAL_STATUSES:
        _LOGGER.info(
            "Rule '%s': %s -> %s in %.2fs (%s attempt(s))",
            rule.name,
            status.entity_id,
            outcome.value,
            status.response_duration,
            status.attempt,
        )
