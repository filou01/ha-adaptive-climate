"""Run contact transitions, PID recalculation and real PWM dispatch together."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.adaptive_climate import climate_control, climate_handlers
from custom_components.adaptive_climate.adaptive import contact_sensors
from custom_components.adaptive_climate.adaptive.contact_sensors import ContactAction, ContactSensorHandler
from custom_components.adaptive_climate.climate_control import ClimateControlMixin
from custom_components.adaptive_climate.climate_handlers import ClimateHandlersMixin
from custom_components.adaptive_climate.managers import control_output, pwm_coordination
from custom_components.adaptive_climate.managers.control_output import ControlOutputManager
from custom_components.adaptive_climate.managers.status_manager import StatusManager
from custom_components.adaptive_climate.pid_controller import PID
from test_pwm_ha_integration import Entity, live


class ContactZone(ClimateHandlersMixin, ClimateControlMixin, Entity):
    def __init__(self, entity_id, hass, output_domain):
        super().__init__(entity_id, hass, output_domain)
        self._temp_lock = asyncio.Lock()
        self._contact_sensor_handler = ContactSensorHandler(["window.one", "window.two"], 120, resume_delay_seconds=600)
        self._contact_resume_unsub = None
        self._contact_resume_stopping = False
        self._contact_was_paused = False
        self._contact_pause_times = {}
        self._humidity_detector = None
        self._force_off_state = False
        self._sensor_stall = 0
        self._output_safety = 0
        self._output_precision = 1
        self._last_sensor_update = 0
        self._previous_temp_time = self._cur_temp_time = None
        self._min_open_time = timedelta(seconds=600)
        self._min_closed_time = timedelta(seconds=600)
        self._transport_delay_minutes = None
        self._last_control_time = 0
        self._cycle_tracker = None
        self._gains_manager = None
        self._night_setback_controller = None
        self._wind_speed = None
        self._ext_temp = 1
        self._current_temp = self._target_temp + 0.4  # Beyond the PID's fade band, so the room starts idle.
        self._control_output = 0
        self._status_manager = StatusManager(self._contact_sensor_handler)
        self._pid_controller = PID(4, 36, 1, ke=2, out_min=0, out_max=100)
        self._kp, self._ki, self._kd, self._ke = 4, 36, 1, 2
        self._pid_controller.mode = "AUTO"
        self._control_output_manager = ControlOutputManager(
            self,
            self._pid_controller,
            self._heater_controller,
            set_previous_temp_time=self._set_previous_temp_time,
            set_cur_temp_time=self._set_cur_temp_time,
            set_control_output=self._set_control_output,
            set_p=self._set_p,
            set_i=self._set_i,
            set_d=self._set_d,
            set_e=self._set_e,
            set_dt=self._set_dt,
        )
        self._maybe_record_ke_observation = Mock()

    def _calculate_night_setback_adjustment(self):
        return self._target_temp, False, {}

    async def set_control_value(self):
        await self.apply()


@pytest.fixture
def contact(live, monkeypatch):
    for module in (climate_control, climate_handlers, contact_sensors, control_output):
        monkeypatch.setattr(module, "time", live.clock)
    dt = SimpleNamespace(utcnow=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(seconds=live.clock.now))
    monkeypatch.setattr(contact_sensors, "dt_util", dt)
    monkeypatch.setattr(climate_handlers, "dt_util", dt)
    monkeypatch.setattr(climate_handlers, "STATE_ON", "on")
    monkeypatch.setattr(climate_handlers, "STATE_OFF", "off")
    hass = live.entities[0].hass
    hass.data = {}
    states = {"window.one": "off", "window.two": "off"}
    hass.states.get.side_effect = lambda entity: SimpleNamespace(
        state=(states if entity in states else live.state)[entity]
    )
    zone = ContactZone("climate.a", hass, live.domain)
    other = live.entities[1]
    registry = pwm_coordination.PWMCoordinationRegistry(hass, live.config)
    for entity in (zone, other):
        entity._pwm_coordination = registry
        registry.bind(entity)
    timers = []

    def call_later(_, delay, callback):
        timer = SimpleNamespace(due=live.clock.now + delay, callback=callback, cancelled=False)
        timers.append(timer)
        return lambda: setattr(timer, "cancelled", True)

    monkeypatch.setattr(climate_handlers, "async_call_later", call_later)

    async def change(sensor, state):
        previous = states[sensor]
        states[sensor] = state
        await zone._async_contact_sensor_changed(
            SimpleNamespace(
                data={
                    "entity_id": sensor,
                    "old_state": SimpleNamespace(state=previous),
                    "new_state": SimpleNamespace(state=state),
                }
            )
        )

    return SimpleNamespace(
        zone=zone,
        other=other,
        group=registry.groups[0],
        registry=registry,
        change=change,
        timers=timers,
        clock=live.clock,
        state=live.state,
        commands=live.commands,
        output=f"{live.domain}.a",
        other_output=f"{live.domain}.b",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("recovered", [False, True])
async def test_last_close_recalculates_fresh_demand_in_both_control_paths(contact, fallback, recovered):
    zone = contact.zone
    if fallback:
        contact.group.fail("restart_storage_error")
    contact.other._control_output = 100
    await contact.other.apply()
    await contact.change("window.one", "on")
    contact.clock.now += 130
    zone._current_temp = 19
    await zone._async_control_heating()
    await contact.change("window.one", "off")
    timer = contact.timers[0]
    assert zone._contact_sensor_handler.resume_remaining() == 600
    assert zone._status_manager._pause_detector.is_learning_paused()
    zone._maybe_record_ke_observation.reset_mock()
    zone._control_output = 100  # stale output must not leak into scheduling
    zone._pid_controller.integral = 0.0 if recovered else 5.0
    zone._current_temp = zone._target_temp + 0.4 if recovered else 20
    contact.clock.now = timer.due
    await contact.other.apply()
    assert contact.state[contact.output] == "off"
    if not fallback:
        assert contact.group._zones[zone.entity_id].requested == 0
    await timer.callback(None)
    assert zone._dt == 0
    assert zone._pid_controller.derivative == 0
    assert zone._pid_controller.integral == (0 if recovered else 5)
    assert not zone._status_manager._pause_detector.is_learning_paused()
    zone._maybe_record_ke_observation.assert_not_called()
    assert (zone._control_output == 0) is recovered
    if not fallback:
        ledger = contact.group._zones[zone.entity_id]
        assert ledger.priority_start_count == 0
        assert (ledger.requested == 0) is recovered
    if recovered:
        assert contact.state[contact.output] == "off"
    assert contact.state[contact.other_output] == "on"
    assert not [entry for entry in contact.commands if entry[1:] == ("turn_off", contact.other_output)]


@pytest.mark.asyncio
async def test_reopening_multiple_contacts_and_unavailable_never_trigger_stale_timer(contact):
    zone = contact.zone
    contact.other._control_output = 0
    await contact.change("window.one", "on")
    await contact.change("window.two", "on")
    contact.clock.now += 70  # shorter than opening pause, long enough for an idle room
    await contact.change("window.one", "off")
    await contact.change("window.two", "unavailable")
    assert not contact.timers
    await contact.change("window.two", "off")
    timer = contact.timers[0]
    await contact.change("window.two", "off")
    assert len(contact.timers) == 1
    contact.clock.now += 20
    await contact.change("window.one", "on")
    assert timer.cancelled
    assert zone._status_manager.is_paused("heat")
    await contact.change("window.one", "off")
    assert len(contact.timers) == 2
    contact.clock.now = timer.due
    await timer.callback(None)
    assert not contact.commands
    zone._stop_contact_resume_timer()
    assert contact.timers[1].cancelled
    await contact.timers[1].callback(None)
    assert not contact.commands


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["humidity", "hvac_off", "stale_sensor"])
async def test_resume_obeys_normal_safety_checks_and_fallback_mid_window(contact, guard):
    zone = contact.zone
    contact.other._control_output = 0
    await contact.change("window.one", "on")
    contact.clock.now += 70
    await contact.change("window.one", "off")
    timer = contact.timers[-1]
    contact.group.fail("restart_storage_error")
    zone._current_temp = 19
    if guard == "humidity":
        zone._humidity_detector = SimpleNamespace(should_pause=lambda: True)
        zone._status_manager = StatusManager(zone._contact_sensor_handler, zone._humidity_detector)
    elif guard == "hvac_off":
        zone.hvac_mode = zone._hvac_mode = climate_control.HVACMode.OFF
    else:
        zone._sensor_stall = 100
        zone._last_sensor_update = contact.clock.now
    contact.clock.now = timer.due
    await timer.callback(None)
    assert contact.state[contact.output] == "off"
    if guard == "humidity":
        assert zone._status_manager.is_paused("heat", ignore_contact_resume=True)
        zone._humidity_detector.should_pause = lambda: False
        zone._ext_temp = -50  # genuine continuous demand is still allowed
        await zone._async_control_heating()
        assert zone._control_output == 100
        assert contact.state[contact.output] == "on"


def test_restart_only_restores_the_unelapsed_time_and_open_contacts_cancel_it(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 500.0)
    monkeypatch.setattr(contact_sensors, "time", clock)
    handler = ContactSensorHandler(["window"], resume_delay_seconds=600)
    handler.update_contact_states({"window": None})
    handler.restore_resume_settling(240)
    assert handler.resume_remaining() == 240
    handler.update_contact_states({"window": True}, heating_mode=True)
    assert not handler.resume_settling
    handler.restore_resume_settling(240)
    assert not handler.resume_settling


@pytest.mark.asyncio
async def test_real_setpoint_raise_preserves_priority_through_contact_settling(contact):
    zone = contact.zone
    contact.other._control_output = 0
    await contact.change("window.one", "on")
    contact.clock.now += 70
    await contact.change("window.one", "off")
    timer = contact.timers[-1]
    zone._set_target_temp(24)
    await zone._async_control_heating()
    assert contact.state[contact.output] == "off"
    contact.clock.now = timer.due
    await timer.callback(None)
    assert contact.group._zones[zone.entity_id].priority_start_count == 1
    assert contact.state[contact.output] == "on"


@pytest.mark.parametrize("action", list(ContactAction))
def test_short_contact_only_settles_for_pause_and_idle_heat(action):
    handler = ContactSensorHandler(["window"], 120, action=action, resume_delay_seconds=600)
    at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    handler.update_contact_states({"window": True}, at, heating_mode=True)
    handler.update_contact_states({"window": False}, at + timedelta(seconds=5), heating_mode=True)
    assert not handler.resume_settling
    handler.update_contact_states({"window": True}, at + timedelta(seconds=10), heating_mode=True)
    handler.update_contact_states(
        {"window": False}, at + timedelta(seconds=100), heating_mode=True, heating_active=True
    )
    assert not handler.resume_settling
    handler.update_contact_states({"window": True}, at + timedelta(seconds=110), heating_mode=True)
    handler.update_contact_states({"window": False}, at + timedelta(seconds=200), heating_mode=True)
    assert handler.resume_settling is (action is ContactAction.PAUSE)
