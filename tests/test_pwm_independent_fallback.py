"""Exercise the normal heater dispatcher after optional PWM failures."""

import asyncio
from copy import deepcopy
import sys
from types import SimpleNamespace

import pytest

from custom_components.adaptive_climate.managers import pwm_coordination
from custom_components.adaptive_climate.managers import pwm_storage
from custom_components.adaptive_climate.adaptive import persistence
from test_pwm_ha_integration import Entity, live
from test_pwm_restart import journal


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", [None, "truncated", {"version": 2, "pwm_coordination": {}}])
async def test_four_zones_heat_on_every_boot_with_unusable_storage(journal, corruption):
    live = journal.live
    hass = live.entities[0].hass
    for label in ("c", "d"):
        live.state[f"{live.domain}.{label}"] = "off"
        live.entities.append(Entity(f"climate.{label}", hass, live.domain))
        live.config["groups"][0]["zones"].append({"entity": f"climate.{label}", "hydraulic_weight": 1})
    journal.disk.data = corruption
    for _ in range(3):
        await journal.reboot()
        journal.advance(3600)
        for entity in live.entities:
            entity._control_output = 40
            await entity.apply()
        assert all(state == "on" for state in live.state.values())
        assert live.registry.diagnostics("climate.a")["control_owner"] == "independent"
        journal.advance(1560)
        for entity in live.entities:
            await entity.apply()
        assert all(state == "off" for state in live.state.values())
    assert len(live.commands) == 24


@pytest.mark.asyncio
async def test_slow_initialization_cannot_hold_up_heating_or_reacquire_ownership(journal, monkeypatch):
    live = journal.live
    hass = live.entities[0].hass
    registry = pwm_coordination.PWMCoordinationRegistry(hass, live.config)
    started, release = asyncio.Event(), asyncio.Event()
    real_init = registry.async_initialize

    async def delayed(store):
        started.set()
        await release.wait()
        await real_init(store)

    monkeypatch.setattr(registry, "async_initialize", delayed)
    hass.async_create_background_task.side_effect = lambda coroutine, _, **kwargs: asyncio.create_task(coroutine)
    registry.start_initialization(journal.store)
    initializer = registry._initialization_task
    await asyncio.wait_for(started.wait(), 1)
    for entity in live.entities:
        entity._pwm_coordination = registry
        registry.bind(entity)
    journal.advance(3600)
    await live.entities[0].apply()
    assert live.state[f"{live.domain}.a"] == "on"
    assert registry.groups[0].reason == "journal_initialization_pending"
    release.set()
    await asyncio.wait_for(initializer, 1)
    assert registry.diagnostics("climate.a")["control_owner"] == "independent"
    assert len(live.commands) == 1


@pytest.mark.asyncio
async def test_valid_journal_cannot_reclaim_heat_delivered_independently(journal):
    live = journal.live
    await live.entities[0].apply()
    previous = deepcopy(journal.disk.data)
    registry = pwm_coordination.PWMCoordinationRegistry(live.entities[0].hass, live.config)
    await registry.async_initialize(journal.store)
    registry.bind(live.entities[0], independent_since_checkpoint=True)
    registry.bind(live.entities[1])
    assert registry.groups[0].reason == "previous_independent_heating"
    assert journal.disk.data == previous


@pytest.mark.asyncio
async def test_reconcile_exception_releases_ordinary_control_and_old_timer_is_inert(journal, monkeypatch):
    live = journal.live
    group = live.registry.groups[0]
    timer = []
    monkeypatch.setattr(group, "_later", lambda _, wake: timer.append(wake) or (lambda: None))
    await live.entities[0].apply()
    assert timer

    async def fail(_):
        raise ValueError("corrupt runtime plan")

    monkeypatch.setattr(group, "_reconcile", fail)
    live.entities[1]._control_output = 100
    await live.entities[0].apply()
    assert group.reason == "scheduler_exception"
    hass = live.entities[0].hass
    before = hass.async_create_task.call_count
    timer[-1]()
    assert hass.async_create_task.call_count == before
    journal.advance(3600)
    await live.entities[1].apply()
    assert live.state[f"{live.domain}.b"] == "on"
    await live.entities[1].apply()
    assert [command[1] for command in live.commands].count("turn_on") == 2


@pytest.mark.asyncio
async def test_stalled_checkpoint_releases_heat_before_disk_recovers(journal, monkeypatch):
    live = journal.live
    journal.disk.block = True
    monkeypatch.setattr(pwm_storage, "CHECKPOINT_TIMEOUT_SECONDS", 0.02)
    try:
        await asyncio.wait_for(live.entities[0].apply(), 1)
        assert live.registry.groups[0].reason == "restart_storage_error"
        assert not live.commands
        journal.advance(3600)
        await live.entities[0].apply()
        assert live.state[f"{live.domain}.a"] == "on"
    finally:
        journal.disk.release.set()
        async with live.registry._journal._lock:
            pass
    assert len(live.commands) == 1


def test_missing_pwm_store_hook_preserves_normal_learning_store(monkeypatch):
    class StandardStore:
        def __init__(self, hass, version, key):
            self.key = key

    monkeypatch.setattr(sys.modules["homeassistant.helpers.storage"], "Store", StandardStore)
    hass = SimpleNamespace(data={"adaptive_climate": {"pwm_coordination": object()}})
    store = persistence._create_store(hass, persistence.STORAGE_VERSION, persistence.STORAGE_KEY)
    assert type(store) is StandardStore
    assert store.key == persistence.STORAGE_KEY


@pytest.mark.asyncio
async def test_failure_to_schedule_optional_initialization_allows_normal_heating(live):
    hass = live.entities[0].hass
    registry = pwm_coordination.PWMCoordinationRegistry(hass, live.config)
    hass.async_create_background_task.side_effect = RuntimeError("initialization not scheduled")
    registry.start_initialization(SimpleNamespace())
    for zone in live.entities:
        zone._pwm_coordination = registry
        registry.bind(zone)
        await zone.apply()
    assert all(state == "on" for state in live.state.values())
    assert registry.diagnostics("climate.a")["control_owner"] == "independent"
