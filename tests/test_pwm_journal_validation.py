"""Recovery of the recorded v18 overflow and the shared journal invariants."""

import copy
import json
from pathlib import Path

import pytest

from custom_components.adaptive_climate.managers.pwm_journal_validation import recover_overflows, validate_journal
from test_pwm_ha_integration import live
from test_pwm_restart import journal


@pytest.fixture
def overflow():
    path = Path(__file__).parent / "fixtures" / "pwm_v18_overflow.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    entity = next(entity for entity, row in data["zones"].items() if row["allocation"] > data["period"])
    return data, entity


def test_recorded_v18_overflow_is_repaired_once(overflow):
    data, entity = overflow
    original = copy.deepcopy(data)
    args = ("test_pump", data["members"], data["period"])
    with pytest.raises(ValueError, match=rf"{entity}: allocation=3634.8"):
        validate_journal(*args, data, data["at"])
    revised, cancelled = recover_overflows(*args[:2], data, data["at"])
    assert data == original
    before, after = data["zones"][entity], revised["zones"][entity]
    assert cancelled == {entity: pytest.approx(34.8)}
    assert after["credit"] == pytest.approx(before["credit"] - 34.8)
    assert after["cancelled"] == pytest.approx(before["cancelled"] + 34.8)
    assert after["delivered"] == before["delivered"]
    assert after["requested"] == before["requested"]
    assert after["pulse"] == [3600, 0, False]
    assert recover_overflows(*args[:2], revised, data["at"]) == (revised, {})


@pytest.mark.parametrize("credit", [10.0, 0.0, -14.0])
@pytest.mark.parametrize("on,pending", [(True, False), (False, True), (False, False)])
def test_repair_only_retires_remaining_credit_and_preserves_safety_provenance(overflow, credit, on, pending):
    data, entity = overflow
    row = data["zones"][entity]
    row["cancelled"] += row["credit"] - credit
    row["credit"] = credit
    row["controller"]["on"] = on
    row["pending_on"] = pending
    row["recovery_not_before"] = row["at"] + 300
    revised, _ = recover_overflows("test_pump", data["members"], data, data["at"])
    repaired = revised["zones"][entity]
    assert repaired["credit"] == min(0, credit)
    for field in ("delivered", "uncertain", "controller", "pending_on", "recovery_not_before"):
        assert repaired[field] == row[field]


def test_unrecognized_overflow_and_large_balance_errors_are_rejected(overflow):
    data, entity = overflow
    row = data["zones"][entity]
    row["pulse"][2] = True
    with pytest.raises(ValueError, match=r"allocation=3634\.8"):
        recover_overflows("test_pump", data["members"], data, data["at"])
    row["pulse"][2] = False
    row["requested"] = 1e11
    row["delivered"] = row["requested"] - row["credit"] - row["cancelled"] + 0.5
    with pytest.raises(ValueError, match="delivered \\+ credit \\+ cancelled"):
        recover_overflows("test_pump", data["members"], data, data["at"])


@pytest.mark.asyncio
async def test_repaired_snapshot_is_persisted_before_restore_and_is_idempotent(journal):
    live = journal.live
    entity = live.entities[0]
    live.entities[1]._control_output = 0
    entity._control_output = 99.3
    await entity.apply()
    saved = journal.disk.data["pwm_coordination"]["pump"]["zones"][entity.entity_id]
    saved["allocation"] = saved["pulse"][0] = 3634.8
    saved["requested"] += 34.8
    saved["credit"] += 34.8
    writes = journal.disk.saves
    await journal.reboot()
    assert live.registry.groups[0].mode == "active"
    assert journal.disk.saves == writes + 1
    assert journal.ledger().allocation == 3600
    await journal.reboot()
    assert journal.disk.saves == writes + 1
    assert journal.ledger().allocation == 3600


@pytest.mark.asyncio
async def test_invalid_candidate_cannot_replace_last_valid_checkpoint(journal):
    live = journal.live
    await live.entities[0].apply()
    previous = copy.deepcopy(journal.disk.data)
    journal.ledger().allocation = 3634.8
    with pytest.raises(RuntimeError):
        await live.registry.async_save()
    assert journal.disk.data == previous
