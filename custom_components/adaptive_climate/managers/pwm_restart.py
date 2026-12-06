"""Versioned PWM journals; wall time crosses restarts, monotonic time runs control."""

from __future__ import annotations

from .pwm_journal_validation import number, validate_journal
from typing import Any, TYPE_CHECKING

from .pwm_pulse import Pulse

if TYPE_CHECKING:
    from .pwm_coordination import HAZoneAdapter
    from .pwm_load_balancing_manager import PWMLoadBalancingManager


def controller_state(adapter: HAZoneAdapter, now: float, wall: float) -> dict[str, Any]:
    entity = adapter.entity
    heater = entity._heater_controller
    at = entity._get_cycle_start_time()
    pipeline = heater._heat_pipeline
    return {
        "outputs": list(adapter.outputs),
        "on": adapter.active(),
        "reconcile_off": adapter.restart_force_off,
        "switch_at": wall + at - now if entity._last_heat_cycle_time is not None else wall,
        "accumulator": heater.duty_accumulator_seconds,
        "accumulator_at": (
            wall + heater._last_accumulator_calc_time - now if heater._last_accumulator_calc_time is not None else None
        ),
        "opened_at": wall + pipeline._valve_opened_at - now
        if pipeline is not None and pipeline._valve_opened_at is not None
        else None,
        "closed_at": wall + pipeline._valve_closed_at - now
        if pipeline is not None and pipeline._valve_closed_at is not None
        else None,
        "q_at_close": pipeline._q_at_close if pipeline is not None else 0.0,
    }


def restore_controller(adapter: HAZoneAdapter, row: dict[str, Any], now: float, wall: float) -> None:
    state = row["controller"]
    if state["outputs"] != list(adapter.outputs) or not isinstance(state["on"], bool):
        raise ValueError("PWM output configuration changed")

    def stamp(value: Any) -> float | None:
        if value is None:
            return None
        at = number(value)
        if at > wall + 5:
            raise ValueError("PWM journal timestamp is in the future")
        return now - max(0.0, wall - at)

    switched = stamp(state["switch_at"])
    opened, closed = stamp(state["opened_at"]), stamp(state["closed_at"])
    number(state["accumulator"])
    q_at_close = number(state["q_at_close"])
    pending = row["pending_on"]
    if not isinstance(pending, bool):
        raise ValueError("Invalid PWM pending command")
    reconcile = state.get("reconcile_off", False)
    if not isinstance(reconcile, bool):
        raise ValueError("Invalid PWM reconciliation state")
    matches = state["on"] == adapter.active() and not pending and not reconcile
    entity = adapter.entity
    # A mismatching state has no trustworthy last edge. Start its minimum guard
    # now; an uncertain in-flight ON is reconciled OFF through HeaterController.
    entity._set_last_heat_cycle_time(switched if matches and switched is not None else now)
    entity._set_time_changed(entity._get_cycle_start_time())
    adapter.restart_force_off = adapter.active() and not matches
    heater = entity._heater_controller
    # Preserve earned credit, but never accrue the unobserved offline interval.
    debit = number(row["pulse"][1]) if pending else 0.0
    heater.set_duty_accumulator(max(0.0, number(state["accumulator"]) - debit))
    heater._last_accumulator_calc_time = now if state["accumulator_at"] is not None else None
    pipeline = heater._heat_pipeline
    if pipeline is not None and matches:
        pipeline._valve_opened_at, pipeline._valve_closed_at = opened, closed
        pipeline._q_at_close = max(0.0, q_at_close)


def seed_reconfigured_controller(adapter: HAZoneAdapter, row: dict[str, Any] | None, now: float, wall: float) -> None:
    """Keep a verified output's edge or start a full minimum-time guard for its observed state."""
    state = row["controller"] if row is not None else None
    if (
        row is not None
        and state is not None
        and state["outputs"] == list(adapter.outputs)
        and state["on"] == adapter.active()
        and state["switch_at"] is not None
        and not row["pending_on"]
        and not state.get("reconcile_off", False)
    ):
        restore_controller(adapter, row, now, wall)
    else:
        adapter.entity._set_last_heat_cycle_time(now)
        adapter.entity._set_time_changed(now)

    adapter.entity._heater_controller.reset_duty_accumulator()


def snapshot(group: PWMLoadBalancingManager, now: float, wall: float) -> dict[str, Any]:
    rows = {}
    for entity, zone in group._zones.items():
        group._sample(zone, now)
        rows[entity] = {
            "at": wall,
            "priority": zone.priority,
            "priority_at": wall + zone.priority_at - now if zone.priority_at is not None else None,
            "pending_priority": zone.pending_priority,
            "owed_at": wall + zone.owed_since - now if zone.owed_since is not None else None,
            "priority_count": zone.priority_start_count,
            "priority_latency": zone.priority_latency_ms,
            "blocked_count": zone.priority_blocked_count,
            "blocked_reason": zone.priority_blocked_reason,
            "max_deferral": zone.max_deferral,
            "controller": zone.adapter.checkpoint_state(now, wall),
            "credit": zone.credit,
            "allocation": zone.allocation,
            "epoch": zone.epoch,
            "output": zone.output_value,
            "signature": list(zone.target_signature),
            "pulse": [zone.pulse.seconds, zone.pulse.accumulator_debit, zone.pulse.continuous],
            "next_at": wall + zone.next_budget_at - now if zone.next_budget_at is not None else None,
            "budget_anchor_at": wall + zone.budget_anchor_at - now if zone.budget_anchor_at is not None else None,
            "period_delivered": zone.period_delivered,
            "recovery_not_before": wall + zone.recovery_not_before - now
            if zone.recovery_not_before is not None
            else None,
            "requested": zone.requested,
            "delivered": zone.delivered,
            "cancelled": zone.cancelled_balance,
            "pending_on": zone.pending_on,
            "pending_start_epoch": zone.pending_start_epoch,
            "last_start_epoch": zone.last_start_epoch,
            "last_start_at": wall + zone.last_start_at - now if zone.last_start_at is not None else None,
            "allocation_started": zone.allocation_started,
            "last_ordinary_start_epoch": zone.last_ordinary_start_epoch,
            "suppressed_ordinary_starts": zone.suppressed_ordinary_starts,
            "uncertain": zone.uncertain_seconds,
        }
        if zone.zero_revision_known:
            rows[entity]["zero_revision_known"] = True
    return {
        "version": 1,
        "at": wall,
        "period": group._period,
        "origin_at": wall + group._origin - now if group._origin is not None else wall,
        "members": group.members,
        "zones": rows,
    }


def restore(group: PWMLoadBalancingManager, data: dict[str, Any], now: float, wall: float) -> None:
    """Restore the same entitlement once; never replay missed offline periods."""
    validate_journal(group.name, group.members, group._period, data, wall)
    saved_at = number(data["at"])
    origin = number(data["origin_at"])
    group._origin = now - max(0.0, wall - origin)
    for entity, zone in group._zones.items():
        if entity in group.restored_members:
            continue
        row = data["zones"][entity]
        row_at = number(row.get("at", saved_at))
        if row_at > wall + 5:
            raise ValueError("PWM row timestamp is in the future")
        offline = max(0.0, wall - row_at)
        zone.credit, zone.allocation = number(row["credit"]), number(row["allocation"])
        zone.requested, zone.delivered = number(row["requested"]), number(row["delivered"])
        zone.cancelled_balance = number(row["cancelled"])
        zone.uncertain_seconds = number(row["uncertain"])
        zone.epoch, zone.output_value = int(row["epoch"]), number(row["output"])
        zone.target_signature = tuple(row["signature"])
        zone.priority = row.get("priority", False)
        zone.pending_priority = row.get("pending_priority", False)
        zone.priority_at = now - (wall - row["priority_at"]) if row.get("priority_at") is not None else None
        zone.owed_since = now - (wall - row["owed_at"]) if row.get("owed_at") is not None else None
        zone.priority_start_count = int(row.get("priority_count", 0))
        zone.priority_latency_ms = row.get("priority_latency")
        zone.priority_blocked_count = int(row.get("blocked_count", 0))
        zone.priority_blocked_reason = row.get("blocked_reason")
        zone.max_deferral = number(row.get("max_deferral", 0))
        if "last_start_epoch" in row:
            zone.last_start_epoch = row["last_start_epoch"]
        elif row["delivered"] > 0 or row["controller"]["on"] or row["pending_on"]:
            # Legacy journals have no explicit allowance. The last known edge
            # conservatively spends that period, including an OFF edge after a
            # wrapped pulse. Do not retroactively classify it as ordinary.
            edge = row["controller"]["switch_at"]
            edge = number(edge) if edge is not None else row_at
            zone.last_start_epoch = max(-1, int((edge - origin) // group._period))
        zone.allocation_started = (
            row.get("allocation_started", row["controller"]["on"] or zone.last_start_epoch >= zone.epoch)
            or row["pending_on"]
        )
        zone.last_ordinary_start_epoch = row.get("last_ordinary_start_epoch", -1)
        zone.suppressed_ordinary_starts = row.get("suppressed_ordinary_starts", 0)
        if row["pending_on"]:
            pending_epoch = row.get("pending_start_epoch")
            if pending_epoch is None:
                pending_epoch = int((row_at - origin) // group._period)
            zone.last_start_epoch = max(zone.last_start_epoch, pending_epoch)
            if zone.adapter.active():
                # The uncertain ON may belong to the recovery period. Reconcile
                # it OFF without allowing a second ordinary start in that period.
                zone.last_start_epoch = max(zone.last_start_epoch, group.period_epoch(now))
        started_at = row.get("last_start_at")
        if row["pending_on"]:
            # The command may have executed after its pre-ON checkpoint. Its
            # exact time is unknown; recovery must not shorten the spacing guard.
            zone.last_start_at = now
        elif started_at is not None:
            zone.last_start_at = now + number(started_at) - wall
        elif zone.last_start_epoch >= 0:
            # Older journals may retain the pipeline's last open command. Use
            # it only when it agrees with the observed start epoch; otherwise
            # its epoch end (or the saved row) is a conservative upper bound.
            latest = min(row_at, origin + (zone.last_start_epoch + 1) * group._period)
            opened = row["controller"].get("opened_at")
            if opened is not None:
                opened = number(opened)
                if origin + zone.last_start_epoch * group._period <= opened <= latest:
                    latest = opened
            zone.last_start_at = now + latest - wall
        recovery_guard = row.get("recovery_not_before")
        zone.recovery_not_before = now + number(recovery_guard) - wall if recovery_guard is not None else None
        if row["pending_on"] or (started_at is None and zone.last_start_at is not None):
            zone.recovery_not_before = max(zone.recovery_not_before or now, zone.last_start_at + group._period)
        zone.pulse = Pulse(*row["pulse"])
        next_at = row["next_at"]
        zone.next_budget_at = now + number(next_at) - wall if next_at is not None else None
        anchor = row.get("budget_anchor_at")
        zone.budget_anchor_at = (
            now + number(anchor) - wall
            if anchor is not None
            else zone.next_budget_at - group._period
            if zone.next_budget_at is not None
            else None
        )
        # Legacy journals have no per-reservation observed delivery. Unknown is
        # distinct from zero until the first new entitlement is issued.
        zone.period_delivered = row.get("period_delivered")
        expired = next_at is not None and next_at <= wall
        saved_on = row["controller"]["on"]
        observed_on = zone.adapter.active()
        zone.zero_revision_known = (
            row.get("zero_revision_known", False)
            and not expired
            and saved_on
            and observed_on
            and not row["pending_on"]
            and not zone.adapter.restart_force_off
        )
        if row["pending_on"] or saved_on != observed_on:
            uncertain = max(0.0, zone.credit)
        elif zone.zero_revision_known:
            # There may be no positive credit until demand returns. Reserve
            # the possible offline ON time before that later revision can use it.
            uncertain = min(offline, group._period)
        else:
            uncertain = min(max(0.0, zone.credit), offline) if saved_on else 0.0
        # Unobserved time is neither verified delivery nor a new catch-up pulse.
        zone.credit -= uncertain
        zone.cancelled_balance += uncertain
        zone.uncertain_seconds += uncertain
        if expired:
            zone.cancelled_balance += max(0.0, zone.credit)
            zone.credit = min(0.0, zone.credit)
            zone.epoch, zone.allocation, zone.pulse = -1, 0.0, Pulse(0.0)
            # Keep the expired release on its original lattice. The first
            # live allocation skips offline periods without moving the anchor.
        group.restored_members.add(entity)
        zone.restart_pending = True
        zone.sampled_at, zone.observed_on = now, observed_on
    group.mode, group.reason = "active", "restart_restored"
    group._observed_group = {entity for entity, zone in group._zones.items() if zone.adapter.active()}
    group._pump_sample = now
