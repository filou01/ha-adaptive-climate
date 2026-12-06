"""Home Assistant lifecycle boundary for pump-aware PWM groups."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from typing import Any, TYPE_CHECKING

from homeassistant.components.climate import HVACMode
from homeassistant.core import callback, split_entity_id
from homeassistant.util import dt as dt_util
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .heater_actuation import ActuationResult
from .pwm_journal_validation import number, recover_saved_journal, validate_journal
from .pwm_load_balancing_manager import PWMLoadBalancingManager
from .pwm_pulse import Pulse, prepare_pulse

if TYPE_CHECKING:
    from ..climate import AdaptiveThermostat
    from ..adaptive.persistence import LearningDataStore

_LOGGER = logging.getLogger(__name__)


class HAZoneAdapter:
    """Translate a live, restored entity into the narrow scheduler protocol."""

    def __init__(self, entity: AdaptiveThermostat) -> None:
        self.entity = entity
        self.entity_id = entity.entity_id
        self.period = float(entity._pwm)
        self.outputs = tuple(entity._heater_controller.get_entities(HVACMode.HEAT))
        self.blocked = False
        self.restart_force_off = False

    def continuous_demand(self) -> bool:
        return self.output() >= self.entity._heater_controller._difference

    def ready(self) -> bool:
        entity = self.entity
        return entity.hvac_mode == HVACMode.OFF or bool(
            entity._active
            and entity._current_temp is not None
            and entity._target_temp is not None
            and entity._control_output is not None
        )

    def checkpoint_state(self, now: float, wall: float) -> dict[str, Any]:
        from .pwm_restart import controller_state

        return controller_state(self, now, wall)

    def eligible(self) -> bool:
        entity = self.entity
        return bool(
            entity._active
            and not self.blocked
            and not entity._force_off
            and entity.hvac_mode == HVACMode.HEAT
            and entity._current_temp is not None
            and entity._target_temp is not None
            and not entity._status_manager.is_paused("heat")
            and self.output() > 0
        )

    def available(self) -> bool:
        return self.entity.entity_id == self.entity_id and all(
            (state := self.entity.hass.states.get(output)) is not None and state.state in ("on", "off")
            for output in self.outputs
        )

    def active(self) -> bool:
        return self.entity._heater_controller.is_active(HVACMode.HEAT)

    def active_elapsed(self, now: float) -> float:
        return max(0.0, now - self.entity._get_cycle_start_time()) if self.active() else 0.0

    def output(self) -> float:
        stall = getattr(self.entity, "_sensor_stall", 0)
        updated = getattr(self.entity, "_last_sensor_update", 0)
        if stall and time.monotonic() - updated > stall:
            return float(self.entity._output_safety or 0.0)
        return float(self.entity._control_output or 0.0)

    def signature(self) -> tuple[object, ...]:
        manager = getattr(self.entity, "_control_output_manager", None)
        target = getattr(manager, "_last_effective_target", None)
        return (self.entity._target_temp if target is None else target, self.entity.hvac_mode)

    def prepare(self, now: float) -> Pulse:
        entity = self.entity
        heater = entity._heater_controller
        # Preserve legacy low-duty protection against firing above target.
        if (
            heater._pwm_controller._calculate_heat_duration(self.output(), heater._difference) < heater.min_open_time
            and entity._current_temp >= entity._target_temp
        ):
            heater.reset_duty_accumulator()
            return Pulse(0.0)
        return prepare_pulse(heater, self.output(), now)

    def minimum_remaining(self, on: bool, now: float) -> float:
        if not on and self.restart_force_off:
            return 0.0
        heater = self.entity._heater_controller
        minimum = heater._min_closed_time if on else heater.effective_min_open_time
        return max(0.0, minimum - (now - self.entity._get_cycle_start_time()))

    def minimum_on_seconds(self) -> float:
        return self.entity._heater_controller.effective_min_open_time

    def invalidate(self) -> None:
        self.entity._heater_controller._actuation.invalidate()

    def commit_credit(self, seconds: float) -> None:
        if seconds:
            heater = self.entity._heater_controller
            heater.set_duty_accumulator(max(0.0, heater.duty_accumulator_seconds - seconds))
            heater._last_accumulator_calc_time = None

    def suspend_accumulation(self) -> None:
        """Do not turn a no-demand or paused interval into earned low-duty heat."""
        heater = self.entity._heater_controller
        if self.output() <= 0:
            heater.reset_duty_accumulator()
        else:
            # A pause may retain previously earned heat, never its idle clock.
            heater._last_accumulator_calc_time = None

    async def command(self, on: bool) -> ActuationResult:
        entity = self.entity
        heater = entity._heater_controller
        # Eligibility is re-read at execution, not inherited from a plan.
        if on and (not self.eligible() or not self.available()):
            return ActuationResult.UNAVAILABLE
        method = heater.async_turn_on if on else heater.async_turn_off
        extra = {"force": True} if not on and self.restart_force_off else {}
        result = await method(
            hvac_mode=HVACMode.HEAT,
            get_cycle_start_time=entity._get_cycle_start_time,
            set_is_heating=entity._set_is_heating,
            set_last_heat_cycle_time=entity._set_last_heat_cycle_time,
            **extra,
        )
        if not on and result in (ActuationResult.CHANGED, ActuationResult.UNCHANGED):
            self.restart_force_off = False
        if result == ActuationResult.CHANGED:
            entity._set_time_changed(time.monotonic())
        entity.async_write_ha_state()
        return result if isinstance(result, ActuationResult) else ActuationResult.FAILED

    def release(self) -> None:
        # Keep actual elapsed state for the legacy PWM time basis. No relay edge
        # is generated merely because output ownership changes.
        self.seed_independent_timing()
        self.entity.hass.async_create_task(self.entity._async_control_heating(calc_pid=False))

    def seed_independent_timing(self) -> None:
        entity = self.entity
        edge = entity._get_cycle_start_time()
        if not edge and self.active():
            # Unknown ON age gets at most one physical minimum-ON guard.
            edge = time.monotonic()
            entity._set_last_heat_cycle_time(edge)
        entity._time_changed = edge


class PWMCoordinationRegistry:
    """Own groups and HA listeners, bound only after real entity readiness."""

    def __init__(self, hass: Any, config: dict[str, Any]) -> None:
        self.hass = hass
        self.groups: list[PWMLoadBalancingManager] = []
        self._store: LearningDataStore | None = None
        self._journal: Any = None
        self._initialization_lock = asyncio.Lock()
        self._initialization_task: asyncio.Task | None = None
        self._stopping = False
        self._journals: dict[str, Any] = {}
        self._by_entity: dict[str, PWMLoadBalancingManager] = {}
        self._adapters: dict[str, HAZoneAdapter] = {}
        self._listeners: dict[str, Any] = {}
        self._recovered: set[str] = set()
        self._reconfigured: set[str] = set()
        self._independent_since_checkpoint: set[str] = set()
        for group in config["groups"]:
            manager = PWMLoadBalancingManager(
                group["name"],
                {z["entity"]: z["hydraulic_weight"] for z in group["zones"]},
                group["handover_overlap_seconds"],
                group["max_deferral_seconds"],
                group["overlap_strategy"],
                self._schedule_later,
                self._create_task,
                now=time.monotonic,
            )
            self.groups.append(manager)
            for zone in manager.members:
                self._by_entity[zone] = manager

    def start_initialization(self, store: LearningDataStore) -> None:
        """Let thermostat setup proceed while the optional journals are read."""
        if self._store is None and self._initialization_task is None and not self._stopping:
            initialization = self._initialize_and_bind(store)
            try:
                self._initialization_task = self.hass.async_create_background_task(
                    initialization, "adaptive_climate PWM journal initialization", eager_start=False
                )
            except Exception:
                initialization.close()
                _LOGGER.exception("Cannot schedule optional PWM initialization")
                for group in self.groups:
                    group.fail("adapter_initialization_failed")

    async def _initialize_and_bind(self, store: LearningDataStore) -> None:
        try:
            await self.async_initialize(store)
            if not self._stopping:
                for adapter in self._adapters.values():
                    self._bind_group_safely(adapter)
        except Exception:
            _LOGGER.exception("PWM initialization failed")
            for group in self.groups:
                group.fail("adapter_initialization_failed")
        finally:
            self._initialization_task = None

    async def async_initialize(self, store: LearningDataStore) -> None:
        """Restore the group journals before zone entities bind."""
        async with self._initialization_lock:
            if self._store is not None:
                return
            try:
                await self._async_initialize_locked(store)
            except asyncio.CancelledError:
                self._store = None
                self._journal = None
                raise

    async def _async_initialize_locked(self, store: LearningDataStore) -> None:
        """Publish initialized callbacks only after migration barriers finish."""
        from .pwm_restart import restore

        if self._store is not None:
            return

        from .pwm_storage import PWMJournalStore

        legacy_repairs: dict[str, dict[str, float]] = {}

        def prepare_legacy(legacy: dict[str, Any]) -> dict[str, Any]:
            prepared = {}
            for group in self.groups:
                if group.name in legacy:
                    state, removed = recover_saved_journal(group.name, legacy[group.name], dt_util.utcnow().timestamp())
                    prepared[group.name] = state
                    if removed:
                        legacy_repairs[group.name] = removed
            return prepared

        self._store = store
        try:
            self._journal = PWMJournalStore(store)
            data = await self._journal.async_load(prepare_legacy)
        except Exception:
            _LOGGER.exception("Cannot initialize dedicated PWM journals")
            for group in self.groups:
                group.fail("restart_storage_error")
            return
        if not isinstance(data, dict):
            for group in self.groups:
                group.fail("restart_state_invalid")
            return
        self._journals = data
        for group in self.groups:
            if group.mode == "fallback" or self._stopping:
                continue
            if group.name in data:
                try:
                    repaired, cancelled = recover_saved_journal(
                        group.name, data[group.name], dt_util.utcnow().timestamp()
                    )
                except (KeyError, TypeError, ValueError, AttributeError):
                    _LOGGER.exception("Invalid PWM restart state for %s", group.name)
                    group.fail("restart_state_invalid")
                    continue
                if repaired["members"] != group.members:
                    self._reconfigured.add(group.name)
                    _LOGGER.info(
                        "PWM group %s: discarding saved allocations after member or weight changes", group.name
                    )
                if cancelled:
                    try:
                        await self._journal.async_save(group.name, repaired, critical=True)
                    except Exception:
                        _LOGGER.exception("Cannot save recovered PWM journal for %s", group.name)
                        group.fail("restart_storage_error")
                        continue
                    self._journals[group.name] = repaired
                removed = cancelled or legacy_repairs.get(group.name)
                if removed:
                    self._recovered.add(group.name)
                    for entity_id, seconds in removed.items():
                        _LOGGER.warning(
                            "PWM journal %s / %s: capped legacy pulse at %s s; cancelled %.3f s undelivered credit",
                            group.name,
                            entity_id,
                            repaired["period"],
                            seconds,
                        )

            async def save(manager: PWMLoadBalancingManager = group) -> None:
                from .pwm_restart import snapshot

                if manager.mode != "active":
                    return
                state = snapshot(manager, time.monotonic(), dt_util.utcnow().timestamp())
                previous = self._journals.get(manager.name, {})
                if manager.name not in self._reconfigured:
                    for entity_id, row in previous.get("zones", {}).items():
                        if entity_id not in state["zones"]:
                            state["zones"][entity_id] = row
                validate_journal(manager.name, manager.members, manager._period, state, state["at"])
                await self._journal.async_save(manager.name, state, manager.checkpoint_critical)
                self._journals[manager.name] = state

            def ready(manager: PWMLoadBalancingManager = group) -> None:
                saved = self._journals.get(manager.name)
                if saved is not None and manager.name not in self._reconfigured:
                    try:
                        period = number(saved["period"])
                        if period <= 0 or any(z.adapter.period != period for z in manager._zones.values()):
                            raise ValueError("PWM restart period changed")
                        manager._period = period
                        restore(manager, saved, time.monotonic(), dt_util.utcnow().timestamp())
                    except (KeyError, TypeError, ValueError, OverflowError):
                        _LOGGER.exception("Invalid PWM restart state for %s", manager.name)
                        manager.fail("restart_state_invalid")

            group.checkpoint = save
            group.on_register = ready

    async def async_save(self) -> None:
        """Flush observed balances before orderly shutdown/unload."""
        for group in self.groups:
            if group.mode == "active":
                async with group._lock:
                    await group.save_checkpoint()

    def stop_scheduling(self) -> None:
        """Invalidate deferred coordination at HA STOP, before the final write."""
        self._stopping = True
        for group in self.groups:
            group.stop_scheduling()

    def _schedule_later(self, delay: float, action: Callable[[], None]) -> Callable[[], None]:
        """Keep timer work and scheduler state on the HA event loop."""

        @callback
        def wake(_: Any) -> None:
            action()

        return async_call_later(self.hass, delay, wake)

    def _create_task(self, coroutine: object) -> None:
        if isinstance(coroutine, Coroutine):
            self.hass.async_create_task(coroutine)

    def bind(self, entity: AdaptiveThermostat, *, independent_since_checkpoint: bool = False) -> None:
        group = self._by_entity.get(entity.entity_id)
        if independent_since_checkpoint and group is not None:
            self._independent_since_checkpoint.add(entity.entity_id)
        try:
            adapter = HAZoneAdapter(entity)
            self._adapters[entity.entity_id] = adapter
        except Exception:
            if group is not None:
                group.fail("adapter_initialization_failed")
            _LOGGER.exception("Cannot create PWM adapter for %s", entity.entity_id)
            return
        if self._initialization_task is not None:
            if adapter.active() and adapter.entity_id in self._by_entity:
                adapter.seed_independent_timing()
            return
        self._bind_group_safely(adapter)

    def _bind_group_safely(self, adapter: HAZoneAdapter) -> None:
        group = self._by_entity.get(adapter.entity_id)
        try:
            self._check_outputs()
            if group is not None and not self._stopping:
                self._bind_group(adapter, group)
        except Exception:
            _LOGGER.exception("Cannot bind PWM adapter for %s", adapter.entity_id)
            if group is not None:
                group.fail("adapter_initialization_failed")

    def _bind_group(self, adapter: HAZoneAdapter, group: PWMLoadBalancingManager) -> None:
        entity = adapter.entity
        if group.mode == "fallback":
            if adapter.active():
                adapter.seed_independent_timing()
            return
        if (
            adapter.period <= 0
            or len(adapter.outputs) != 1
            or entity._cooler_entity_id
            or entity._ac_mode
            or entity._heater_polarity_invert
            or any(split_entity_id(output)[0] not in {"switch", "input_boolean"} for output in adapter.outputs)
        ):
            group.fail(
                "unsupported zone: HEAT-only PWM with one non-inverted switch or input_boolean per zone required"
            )
            return
        heater = entity._heater_controller
        if heater.effective_min_open_time + heater._min_closed_time > adapter.period:
            group.fail("effective minimum ON plus OFF exceeds PWM period")
            return
        saved = self._journals.get(group.name)
        if saved is not None and not group._zones and number(saved["period"]) != adapter.period:
            self._reconfigured.add(group.name)
            _LOGGER.info("PWM group %s: discarding saved allocations after a period change", group.name)

        independent = entity.entity_id in self._independent_since_checkpoint
        reconfigured = group.name in self._reconfigured
        if independent and not reconfigured:
            # A prior run delivered independent heat that the old journal cannot show.
            group.fail("previous_independent_heating")
            return

        if saved is not None:
            from .pwm_restart import restore_controller, seed_reconfigured_controller

            try:
                now, wall = time.monotonic(), dt_util.utcnow().timestamp()
                if reconfigured:
                    if not adapter.available():
                        group.fail("reconfiguration_output_unavailable")
                        return
                    row = None if independent else saved["zones"].get(entity.entity_id)
                    seed_reconfigured_controller(adapter, row, now, wall)
                else:
                    if number(saved["period"]) != adapter.period:
                        raise ValueError(
                            f"PWM period {saved['period']} does not match configured period {adapter.period}"
                        )
                    restore_controller(adapter, saved["zones"][entity.entity_id], now, wall)
            except (KeyError, TypeError, ValueError, OverflowError):
                _LOGGER.exception("Invalid PWM controller restart state for %s", entity.entity_id)
                group.fail("restart_state_invalid")
                if adapter.active():
                    adapter.seed_independent_timing()
                return
        if adapter.active() and saved is None and not entity._get_cycle_start_time():
            group.fail("startup output ON with unknown elapsed time; restart group with outputs OFF")
            return
        entity._heater_controller.enable_safe_actuation()
        group.register(adapter)

        @callback
        def state_changed(event: Any) -> None:
            data = event.data
            output = data.get("entity_id")
            state = data.get("new_state")
            if state is not None and state.state in ("on", "off"):
                entity._heater_controller._actuation.observe(output, state.state == "on")
                old = data.get("old_state")
                if old is not None and old.state != state.state:
                    entity._set_last_heat_cycle_time(time.monotonic())
            if group.mode == "active" and not group._stopping:
                group.observe(entity.entity_id)
                self._create_task(group.update(entity.entity_id, "output_state"))

        self._listeners[entity.entity_id] = async_track_state_change_event(self.hass, adapter.outputs, state_changed)
        if group.mode == "waiting_for_members":
            _LOGGER.warning(
                "PWM group %s waits for all configured entity IDs; independent PWM remains active", group.name
            )

    def _check_outputs(self) -> None:
        owners: dict[str, str] = {}
        for entity, adapter in self._adapters.items():
            for output in adapter.outputs:
                previous = owners.get(output)
                if previous is not None:
                    for member in (previous, entity):
                        group = self._by_entity.get(member)
                        if group is not None:
                            group.fail("shared heater output")
                owners[output] = entity

    def invalidate(self, entity_id: str, urgent: bool = False) -> None:
        adapter = self._adapters.get(entity_id)
        if adapter is not None:
            adapter.blocked = True
        group = self._by_entity.get(entity_id)
        if group is not None and group.mode != "fallback" and not group._stopping:
            group.invalidate(entity_id, urgent)

    async def apply(self, entity_id: str) -> bool:
        for bound_id, candidate in self._adapters.items():
            if candidate.entity.entity_id != bound_id:
                affected = self._by_entity.get(bound_id)
                if affected is not None and affected.mode != "fallback":
                    affected.fail("entity ID changed; reload coordination configuration")
        group = self._by_entity.get(entity_id)
        if group is not None and (self._stopping or group._stopping):
            return True
        if group is None or group.mode == "fallback":
            return False
        adapter = self._adapters.get(entity_id)
        if adapter is None:
            return False
        if adapter.entity.hvac_mode not in (HVACMode.HEAT, HVACMode.OFF):
            group.fail("cooling or mixed mode")
            return False
        if self._initialization_task is not None and (adapter.active() or adapter.output() > 0):
            # Once independent heating can run, old entitlements cannot be
            # restored over it. Keep independent ownership for this HA run.
            group.fail("journal_initialization_pending")
            return False
        adapter.blocked = False
        owned_at_entry = group.mode == "active" and entity_id in group._zones
        result = await group.update(entity_id)
        # A failed invocation is still consumed here. release() schedules the
        # next legacy transaction; never retry ON through two paths in one call.
        return result or owned_at_entry

    def owns(self, entity_id: str) -> bool:
        group = self._by_entity.get(entity_id)
        return group is not None and group.mode == "active" and entity_id in group._zones and not group._stopping

    async def refresh(self, entity_id: str) -> None:
        group = self._by_entity.get(entity_id)
        if group is not None:
            await group.update(entity_id, "safety_or_mode")

    def remove(self, entity_id: str) -> None:
        listener = self._listeners.pop(entity_id, None)
        if listener is not None:
            listener()
        group = self._by_entity.get(entity_id)
        if group is not None:
            group.remove(entity_id)
        self._adapters.pop(entity_id, None)
        self._independent_since_checkpoint.discard(entity_id)

    def close(self) -> None:
        self.stop_scheduling()
        if self._initialization_task is not None:
            self._initialization_task.cancel()
        for listener in self._listeners.values():
            listener()
        self._listeners.clear()
        for group in self.groups:
            group.fail("shutdown", release=False)

    def diagnostics(self, entity_id: str) -> dict[str, object] | None:
        group = self._by_entity.get(entity_id)
        if group is None:
            return None
        result = group.diagnostics(entity_id)
        result["recovery_status"] = (
            "failed"
            if group.reason in ("restart_state_invalid", "restart_storage_error", "restart_reconciliation_failed")
            else "reconfigured"
            if group.name in self._reconfigured and group.mode == "active"
            else "repaired"
            if group.name in self._recovered
            else "not_required"
        )
        return result
