"""Verify manual PID updates through the entity handlers."""

import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.climate import HVACMode

from custom_components.adaptive_climate.climate_pid_services import ClimatePIDServicesMixin
from custom_components.adaptive_climate.const import PIDChangeReason, PIDGains
from custom_components.adaptive_climate.managers import pid_tuning
from custom_components.adaptive_climate.managers.pid_gains_manager import PIDGainsManager
from custom_components.adaptive_climate.managers.pid_tuning import PIDTuningManager
from custom_components.adaptive_climate.pid_controller import PID
from custom_components.adaptive_climate.managers.state_attributes import _format_history_entry


@pytest.fixture
def zone():
    class Zone(ClimatePIDServicesMixin):
        pass

    entity = Zone()
    initial = PIDGains(kp=3.123456, ki=14.123456, kd=1.23456, ke=0.23456)
    controller = PID(**asdict(initial))
    entity._gains_manager = PIDGainsManager(controller, initial)
    control = AsyncMock()
    entity.async_write_ha_state = Mock()
    entity._pid_tuning_manager = PIDTuningManager(entity, controller, entity._gains_manager, control, Mock())
    return entity, controller, initial, control


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"kp": 4.125637},
        {"ki": 0},
        {"kd": 1.71485},
        {"ke": 0.5},
        {"kp": 20, "ki": 12, "kd": 1.7, "ke": 0.5123456},
    ],
)
async def test_manual_gains_apply_persist_and_roll_back(zone, values):
    entity, controller, initial, control = zone
    expected = PIDGains(**(asdict(initial) | values))
    await entity.async_set_pid(**values)

    manager = entity._gains_manager
    assert manager.get_gains() == expected
    assert (controller._Kp, controller._Ki, controller._Kd, controller._Ke) == tuple(asdict(expected).values())
    control.assert_awaited_once_with(calc_pid=True)
    history = manager.get_history(HVACMode.HEAT)
    assert len(history) == 2
    assert history[-1]["reason"] == PIDChangeReason.SERVICE_CALL.value
    assert {gain: history[-1][gain] for gain in values} == values

    # Round-trip the actual state attribute format, then use the public history handler.
    saved = json.loads(json.dumps({"pid_history": {"heating": [_format_history_entry(entry) for entry in history]}}))
    restored = PIDGainsManager(PID(**asdict(initial)), initial)
    restored.restore_from_state(SimpleNamespace(attributes=saved))
    assert restored.get_gains() == expected
    assert len(restored.get_history()) == 2
    entity._gains_manager = restored
    await entity.async_restore_pid_history(index=0)
    assert restored.get_gains() == initial
    assert restored.get_history()[-1]["reason"] == PIDChangeReason.HISTORY_RESTORE.value
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [{}, {"kp": 4, "ke": "broken"}, {"ki": None}, {"kp": True}, {"ki": -1}, {"kd": float("nan")}, {"ke": "inf"}],
)
async def test_invalid_manual_gains_have_no_side_effects(zone, values, monkeypatch):
    class ServiceValidationError(Exception):
        pass

    monkeypatch.setattr(pid_tuning, "ServiceValidationError", ServiceValidationError)
    entity, _, initial, control = zone
    with pytest.raises(ServiceValidationError):
        await entity.async_set_pid(**values)
    assert entity._gains_manager.get_gains() == initial
    assert entity._gains_manager.get_history() == []
    control.assert_not_awaited()
