"""Freeze scheduling during STOP and save one final acknowledged state."""

import asyncio

import pytest

from custom_components.adaptive_climate.managers.pwm_storage import PWMStoreStoppingError
from test_pwm_ha_integration import live
from test_pwm_restart import journal


@pytest.mark.asyncio
async def test_stop_during_pre_on_checkpoint_freezes_edges_and_final_write_wins(journal):
    live = journal.live
    journal.disk.block = True
    control = asyncio.create_task(live.entities[0].apply())
    await asyncio.wait_for(journal.disk.entered.wait(), 2)
    live.registry.stop_scheduling()
    await live.entities[1].apply()  # a sensor update in HA STOP
    assert not live.commands

    final = asyncio.create_task(live.registry.async_save())
    await asyncio.sleep(0)
    assert not final.done()
    journal.disk.release.set()
    await asyncio.wait_for(asyncio.gather(control, final), 2)
    saved = journal.disk.data["pwm_coordination"]["pump"]
    assert all(not row["pending_on"] for row in saved["zones"].values())
    assert not live.commands
    await journal.reboot()
    assert live.registry.groups[0].mode == "active"
    await live.entities[0].apply()
    assert live.state[f"{live.domain}.a"] == "on"


@pytest.mark.asyncio
async def test_store_can_enter_stopping_before_stop_handler(journal, monkeypatch):
    live = journal.live
    store = live.registry._journal._store
    actual_save = store.async_save
    stopping = True

    async def save(data):
        if stopping:
            raise PWMStoreStoppingError(store.key)
        await actual_save(data)

    monkeypatch.setattr(store, "async_save", save)
    await live.entities[0].apply()
    assert live.registry.groups[0].mode == "active"
    assert not journal.ledger().pending_on
    assert not live.commands
    stopping = False
    await live.registry.async_save()
    assert journal.disk.data["pwm_coordination"]["pump"]["zones"]["climate.a"]["pending_on"] is False


@pytest.mark.asyncio
async def test_active_pulse_is_preserved_and_final_failure_does_not_toggle_output(journal):
    live = journal.live
    await live.entities[0].apply()
    journal.advance(240)
    live.registry.stop_scheduling()
    journal.disk.fail = True
    with pytest.raises(RuntimeError):
        await live.registry.async_save()
    assert live.state[f"{live.domain}.a"] == "on"
    assert len(live.commands) == 1
    journal.disk.fail = False
    await live.registry.async_save()
    await journal.reboot()
    assert journal.ledger().delivered == pytest.approx(240)
    assert live.state[f"{live.domain}.a"] == "on"
