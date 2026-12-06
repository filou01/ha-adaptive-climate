"""Verify the forecast and its boundaries separately from actuator decisions."""

import pytest

from custom_components.adaptive_climate.pid_controller import PID
from custom_components.adaptive_climate.pid_controller.heat_loss import HeatLossPrediction


def falling_forecast(excess: float, lead: float) -> float:
    forecast = HeatLossPrediction()
    for step in range(6):
        forecast.weight(step * 300, 23 + excess + (6 - step) * 0.02, 23, 0.5, lead)
    return forecast.weight(1800, 23 + excess, 23, 0.5, lead)


def test_fade_is_continuous_between_setpoint_and_projected_crossing():
    assert 0 < falling_forecast(0.1, 2700) < falling_forecast(0.05, 2700) < falling_forecast(0.001, 2700) < 1
    assert falling_forecast(0.001, 2700) == pytest.approx(1, abs=1e-4)
    assert falling_forecast(0.17999, 2700) == pytest.approx(0, abs=1e-6)
    assert falling_forecast(0.18, 2700) == pytest.approx(0, abs=1e-6)
    assert falling_forecast(0.5, 7200) == 0
    assert falling_forecast(0.1, 1200) == 0
    assert falling_forecast(0.01, float("nan")) == 0


@pytest.mark.parametrize("slope", [0.0, 0.01])
def test_stable_and_rising_temperature_do_not_release_compensation(slope):
    forecast = HeatLossPrediction()
    for step in range(13):
        assert forecast.weight(step * 300, 23.05 + step * slope, 23, 0.5, 2700) == 0


def test_rising_last_measurement_and_setpoint_change_suppress_release():
    forecast = HeatLossPrediction()
    for step in range(7):
        weight = forecast.weight(step * 300, 23.2 - step * 0.02, 23, 0.5, 2700)
    assert weight > 0
    assert forecast.weight(2100, 23.081, 23, 0.5, 2700) == 0
    assert forecast.weight(2400, 23.05, 23.01, 0.5, 2700) == 0
    assert forecast.weight(3600, 23.04, 23.01, 0.5, 2700) == 0


def test_overshoot_only_releases_heat_loss_after_sustained_cooling():
    forecast = HeatLossPrediction()
    pid = PID(0, 0, 0, 0.5, cold_tolerance=0.5, out_min=0, out_max=100)
    temperatures = (
        23.0,
        23.12,
        23.24,
        23.29,
        23.31,
        23.31,
        23.30,
        23.27,
        23.24,
        23.21,
        23.18,
        23.15,
        23.12,
        23.09,
        23.06,
        23.03,
        23.0,
        22.97,
    )
    external = []
    for step, temperature in enumerate(temperatures):
        now = step * 300
        weight = forecast.weight(now, temperature, 23, 0.5, 2700)
        pid.calc(temperature, 23, input_time=now, last_input_time=now - 300, ext_temp=5, heat_loss_weight=weight)
        external.append(pid.external)

    assert external[1:14] == [0] * 13
    assert 0 < external[14] < external[15] < 9
    assert external[16:] == [9, 9]


@pytest.mark.parametrize(
    "temperature,outdoor,weight,expected",
    [(23.1, 5, 0.5, 4.86), (23, 5, 0, 9.72), (22.9, 5, 0, 9.72), (23.5, 5, 1, 0), (23.1, 25, 1, 0)],
)
def test_pid_releases_only_positive_heat_loss_within_tolerance(temperature, outdoor, weight, expected):
    pid = PID(0, 0, 0, 0.5, cold_tolerance=0.5, out_min=0, out_max=100)
    output, _ = pid.calc(temperature, 23, input_time=1000, ext_temp=outdoor, wind_speed=2, heat_loss_weight=weight)
    assert pid.external == pytest.approx(expected)
    assert output == pytest.approx(expected)


def test_nonfinite_wind_does_not_create_proactive_heat():
    pid = PID(0, 0, 0, 0.5, cold_tolerance=0.5, out_min=0, out_max=100)
    output, _ = pid.calc(23.1, 23, input_time=1000, ext_temp=5, wind_speed=float("inf"), heat_loss_weight=0.5)
    assert pid.external == output == 0
