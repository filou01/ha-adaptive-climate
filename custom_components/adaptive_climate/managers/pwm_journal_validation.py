"""Validate the persisted PWM journal before either saving or restoring it."""

from __future__ import annotations

import copy
import math
from typing import Any


def number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -1e12 <= value <= 1e12:
        raise ValueError(f"{value!r} must be a finite number in [-1e12, 1e12]")
    return float(value)


def _check(scope: str, field: str, value: Any, condition: bool, expected: str) -> None:
    if not condition:
        raise ValueError(f"PWM journal {scope}: {field}={value!r}; expected {expected}")


def _number(scope: str, field: str, value: Any, low: float = -1e12, high: float = 1e12) -> float:
    try:
        result = number(value)
    except ValueError as exc:
        raise ValueError(f"PWM journal {scope}: {field}={value!r}; expected a number in [{low}, {high}]") from exc
    _check(scope, field, value, low <= result <= high, f"a number in [{low}, {high}]")
    return result


def _flag(scope: str, field: str, value: Any) -> None:
    _check(scope, field, value, isinstance(value, bool), "a boolean")


def _optional_number(scope: str, field: str, value: Any, high: float = 1e12, low: float = -1e12) -> None:
    if value is not None:
        _number(scope, field, value, low, high)


def _validate_controller(scope: str, state: dict[str, Any], wall: float) -> None:
    outputs = state["outputs"]
    _check(
        scope, "outputs", outputs, isinstance(outputs, list) and all(isinstance(e, str) for e in outputs), "entity IDs"
    )
    _flag(scope, "on", state["on"])
    _flag(scope, "reconcile_off", state.get("reconcile_off", False))
    for key in ("switch_at", "opened_at", "closed_at", "accumulator_at"):
        _optional_number(scope, key, state[key], wall + 5)
    for key in ("accumulator", "q_at_close"):
        _number(scope, key, state[key], 0)


def _validate_zone(scope: str, row: dict[str, Any], period: float, origin: float, saved_at: float, wall: float) -> None:
    row_at = _number(scope, "at", row.get("at", saved_at), origin, min(wall + 5, saved_at + 1e-5))
    _number(scope, "allocation", row["allocation"], 0, period)
    for key in ("requested", "delivered", "uncertain"):
        _number(scope, key, row[key], 0)
    for key in ("credit", "cancelled", "output"):
        _number(scope, key, row[key])
    accounted = math.fsum((row["delivered"], row["credit"], row["cancelled"]))
    # Allow sub-centisecond arithmetic noise and bound relative tolerance using ULPs.
    tolerance = max(0.01, 8 * max(math.ulp(row["requested"]), math.ulp(accounted)))
    _check(
        scope,
        "requested",
        row["requested"],
        abs(row["requested"] - accounted) <= tolerance,
        f"{accounted} ± {tolerance} (delivered + credit + cancelled)",
    )
    epoch = _number(scope, "epoch", row["epoch"], -1)
    _check(scope, "epoch", epoch, epoch.is_integer(), "an integer >= -1")
    pulse = row["pulse"]
    _check(scope, "pulse", pulse, isinstance(pulse, (list, tuple)) and len(pulse) == 3, "[seconds, debit, continuous]")
    _number(scope, "pulse[0]", pulse[0], 0, period)
    _number(scope, "pulse[1]", pulse[1], 0)
    _flag(scope, "pulse[2]", pulse[2])
    signature = row["signature"]
    _check(
        scope,
        "signature",
        signature,
        isinstance(signature, (list, tuple)) and len(signature) == 2 and isinstance(signature[1], str),
        "[target, HVAC mode]",
    )
    _optional_number(scope, "signature[0]", signature[0])
    for key in ("next_at", "budget_anchor_at"):
        _optional_number(scope, key, row.get(key) if key != "next_at" else row[key])
    _optional_number(scope, "recovery_not_before", row.get("recovery_not_before"), row_at + period + 5)
    _optional_number(scope, "period_delivered", row.get("period_delivered"), row["delivered"] + 0.01, 0)
    _flag(scope, "pending_on", row["pending_on"])
    for key in ("priority", "pending_priority", "allocation_started", "zero_revision_known"):
        _flag(scope, key, row.get(key, False))
    if row.get("zero_revision_known", False):
        consistent = (
            row["allocation"] == pulse[0] == pulse[1] == 0
            and not pulse[2]
            and row.get("allocation_started", False)
            and epoch >= 0
            and row["next_at"] is not None
        )
        _check(scope, "zero_revision_known", True, consistent, "a started, zero-duty revision with a release time")
    for key in ("priority_at", "owed_at", "last_start_at"):
        _optional_number(scope, key, row.get(key), min(wall, row_at) + 5)
    for key in ("priority_count", "blocked_count", "max_deferral"):
        _number(scope, key, row.get(key, 0), 0)
    _optional_number(scope, "priority_latency", row.get("priority_latency"), low=0)
    # Converting a monotonic timestamp to UNIX time can round across the exact epoch boundary.
    latest_epoch = int((row_at - origin + 1e-5) // period)
    for key in ("last_start_epoch", "last_ordinary_start_epoch", "pending_start_epoch", "suppressed_ordinary_starts"):
        if key not in row or (key == "pending_start_epoch" and row[key] is None):
            continue
        low = 0 if key in ("pending_start_epoch", "suppressed_ordinary_starts") else -1
        high = 1e12 if key == "suppressed_ordinary_starts" else latest_epoch
        value = row[key]
        _check(scope, key, value, type(value) is int and low <= value <= high, f"an integer in [{low}, {high}]")
    if "last_start_epoch" in row and "last_ordinary_start_epoch" in row:
        _number(scope, "last_ordinary_start_epoch", row["last_ordinary_start_epoch"], -1, row["last_start_epoch"])
    _validate_controller(scope, row["controller"], wall)


def validate_journal(name: str, members: dict[str, float], period: float, data: Any, wall: float) -> None:
    """Apply the same whole-journal checks on restore and before atomic save."""
    try:
        _check(name, "version", data["version"], type(data["version"]) is int and data["version"] == 1, "version 1")
        _check(name, "members", data["members"], data["members"] == members, repr(members))
        _number(name, "period", data["period"], period, period)
        _check(name, "period", period, period > 0, "a positive duration")
        saved_at = _number(name, "at", data["at"], high=wall + 5)
        origin = _number(name, "origin_at", data["origin_at"], high=saved_at)
        zones = data["zones"]
        _check(name, "zones", list(zones), isinstance(zones, dict) and set(zones) == set(members), "all group members")
    except (KeyError, TypeError) as exc:
        raise ValueError(f"PWM journal {name}: missing or malformed group field ({exc})") from exc
    for entity, row in zones.items():
        scope = f"{name} / {entity}"
        try:
            _validate_zone(scope, row, period, origin, saved_at, wall)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"PWM journal {scope}: missing or malformed zone field ({exc})") from exc


def recover_saved_journal(name: str, data: Any, wall: float) -> tuple[Any, dict[str, float]]:
    """Validate a checkpoint against its own recorded group before comparing configurations."""
    members = data.get("members") if isinstance(data, dict) else None
    if not isinstance(members, dict) or not members:
        raise ValueError(f"PWM journal {name}: expected a nonempty member map")
    for entity_id, weight in members.items():
        if not isinstance(entity_id, str) or not entity_id or number(weight) <= 0:
            raise ValueError(f"PWM journal {name}: invalid saved member or weight")
    return recover_overflows(name, members, data, wall)


def recover_overflows(name: str, members: dict[str, float], data: Any, wall: float) -> tuple[Any, dict[str, float]]:
    """Cancel only the undelivered portion of a recognizable v18 overflow."""
    repaired = copy.deepcopy(data)
    removed: dict[str, float] = {}
    if not isinstance(repaired, dict):
        raise ValueError(f"PWM journal {name}: expected an object")
    period = _number(name, "period", repaired.get("period"), 0)
    zones = repaired.get("zones")
    if not isinstance(zones, dict):
        raise ValueError(f"PWM journal {name}: zones={zones!r}; expected a zone map")
    for entity, row in zones.items():
        if not isinstance(row, dict):
            continue  # Report malformed fields with their zone in the validator.
        scope = f"{name} / {entity}"
        pulse = row.get("pulse")
        allocation = _number(scope, "allocation", row.get("allocation"), 0)
        if (
            allocation > period > 0
            and isinstance(pulse, list)
            and len(pulse) == 3
            and pulse[0] == allocation
            and type(pulse[1]) in (int, float)
            and pulse[1] == 0
            and pulse[2] is False
            and 0 < _number(scope, "output", row.get("output")) < 100
            and not row.get("zero_revision_known", False)
        ):
            credit = _number(scope, "credit", row.get("credit"))
            cancelled = _number(scope, "cancelled", row.get("cancelled"))
            excess = min(max(0.0, credit), allocation - period)
            row["allocation"] = pulse[0] = period
            row["credit"] = credit - excess
            row["cancelled"] = cancelled + excess
            removed[entity] = excess
    validate_journal(name, members, period, repaired, wall)
    return repaired, removed
