"""Calibration maths: fitting, conversion, validation, stored formats."""
import json

import pytest

from app.domain.calibration_engine import (
    IDEAL_SLOPE_MV_PER_PH, Calibration, CalibrationEngine, CalibrationError,
    slope_status, validate_buffers,
)

IDEAL = IDEAL_SLOPE_MV_PER_PH


def volts(phs, slope=None, at_ph7=1650.0):
    """Voltages of an ideal electrode whose output falls as pH rises."""
    slope = -IDEAL if slope is None else slope
    return [at_ph7 + slope * (ph - 7.0) for ph in phs]


def test_three_point_ideal_electrode():
    phs = [4.0, 7.0, 10.0]
    result = CalibrationEngine.calculate(phs, volts(phs), 25.0)
    assert result.slope_pct == pytest.approx(100.0)
    assert result.status == "Excellent"
    assert result.ph7_voltage_mv == pytest.approx(1650.0)
    assert len(result.calibration.segments) == 2


def test_five_point_round_trip():
    phs = [1.68, 4.01, 6.86, 9.18, 12.45]
    captured = volts(phs, slope=-0.97 * IDEAL)
    result = CalibrationEngine.calculate(phs, captured, 25.0)
    assert result.slope_pct == pytest.approx(97.0)
    for ph, voltage in zip(phs, captured):
        reading = CalibrationEngine.voltage_to_ph(voltage, result.calibration)
        assert reading.ph == pytest.approx(ph, abs=1e-6)
        assert not reading.out_of_range


def test_points_given_out_of_order_are_sorted():
    phs = [10.0, 4.0, 7.0]
    result = CalibrationEngine.calculate(phs, volts(phs), 25.0)
    assert CalibrationEngine.voltage_to_ph(1650.0, result.calibration).ph == pytest.approx(7.0)


def test_rising_electrode_is_supported():
    phs = [4.0, 7.0, 10.0]
    captured = volts(phs, slope=+IDEAL)
    result = CalibrationEngine.calculate(phs, captured, 25.0)
    assert result.slope_pct == pytest.approx(100.0)
    assert CalibrationEngine.voltage_to_ph(captured[2], result.calibration).ph == pytest.approx(10.0)


def test_noisy_points_use_least_squares_slope():
    phs = [4.0, 7.0, 10.0]
    captured = [v + noise for v, noise in zip(volts(phs), (4.0, -6.0, 3.0))]
    result = CalibrationEngine.calculate(phs, captured, 25.0)
    assert 99.0 < result.slope_pct < 101.0


def test_near_duplicate_voltages_are_rejected():
    with pytest.raises(CalibrationError, match="almost the same voltage"):
        CalibrationEngine.calculate([4.0, 7.0, 10.0], [2000.0, 2000.4, 1300.0], 25.0)


def test_non_monotonic_voltages_are_rejected():
    with pytest.raises(CalibrationError, match="rise or fall steadily"):
        CalibrationEngine.calculate([4.0, 7.0, 10.0], [2000.0, 1200.0, 1500.0], 25.0)


def test_missing_capture_is_rejected():
    with pytest.raises(CalibrationError, match="Not all buffer points"):
        CalibrationEngine.calculate([4.0, 7.0, 10.0], [2000.0, None, 1300.0], 25.0)


def test_no_calibration_gives_no_ph():
    assert CalibrationEngine.voltage_to_ph(1650.0, None).ph is None


def test_voltage_far_outside_span_is_not_a_ph():
    phs = [4.0, 7.0, 10.0]
    calibration = CalibrationEngine.calculate(phs, volts(phs), 25.0).calibration
    reading = CalibrationEngine.voltage_to_ph(1650.0 + 20 * IDEAL, calibration)
    assert reading.ph is None and reading.out_of_range


def test_slightly_outside_span_is_flagged():
    phs = [4.0, 7.0, 10.0]
    calibration = CalibrationEngine.calculate(phs, volts(phs), 25.0).calibration
    inside = CalibrationEngine.voltage_to_ph(volts([10.5])[0], calibration)
    outside = CalibrationEngine.voltage_to_ph(volts([12.0])[0], calibration)
    assert inside.ph == pytest.approx(10.5) and not inside.out_of_range
    assert outside.ph == pytest.approx(12.0) and outside.out_of_range


def test_temperature_compensation():
    phs = [4.0, 7.0, 10.0]
    calibration = CalibrationEngine.calculate(phs, volts(phs), 25.0).calibration
    v_ph4 = volts([4.0])[0]

    same = CalibrationEngine.voltage_to_ph(v_ph4, calibration, 25.0)
    assert same.temperature_compensated and same.ph == pytest.approx(4.0)

    # Hotter sample: more mV per pH, so the same voltage is a smaller distance from pH 7.
    hot = CalibrationEngine.voltage_to_ph(v_ph4, calibration, 50.0)
    assert hot.ph == pytest.approx(7.0 - 3.0 * (298.15 / 323.15))

    # pH 7 is the isopotential point: unaffected by temperature.
    assert CalibrationEngine.voltage_to_ph(1650.0, calibration, 60.0).ph == pytest.approx(7.0)

    # No real temperature -> no compensation.
    plain = CalibrationEngine.voltage_to_ph(v_ph4, calibration, None)
    assert not plain.temperature_compensated and plain.ph == pytest.approx(4.0)


def test_stored_json_round_trip():
    phs = [1.68, 4.01, 6.86, 9.18, 12.45]
    calibration = CalibrationEngine.calculate(phs, volts(phs), 22.5).calibration
    restored = Calibration.from_stored(calibration.to_json())
    assert restored.temperature_c == 22.5
    for ph in (2.0, 5.5, 7.0, 11.0):
        voltage = volts([ph])[0]
        assert CalibrationEngine.voltage_to_ph(voltage, restored).ph == pytest.approx(ph)


def test_flat_triples_are_readable():
    phs = [4.0, 7.0, 10.0]
    calibration = CalibrationEngine.calculate(phs, volts(phs), 25.0).calibration
    restored = Calibration.from_stored(json.dumps(calibration.to_flat()))
    assert CalibrationEngine.voltage_to_ph(1650.0, restored).ph == pytest.approx(7.0)


@pytest.mark.parametrize("stored", [
    None, "", "not json", "[]", "{}", json.dumps([0.0, 0.0]), json.dumps([1.0]),
    json.dumps({"version": 2, "segments": []}),
])
def test_unusable_stored_calibration_is_none(stored):
    assert Calibration.from_stored(stored) is None


@pytest.mark.parametrize("pct,expected", [
    (100.0, "Excellent"), (95.0, "Excellent"), (105.0, "Excellent"),
    (94.9, "Good"), (90.0, "Good"), (110.0, "Good"), (105.1, "Good"),
    (89.9, "Poor"), (110.1, "Poor"), (0.0, "Poor"),
])
def test_slope_bands(pct, expected):
    assert slope_status(pct) == expected


def test_validate_buffers_accepts_good_sets():
    assert validate_buffers("3_point", [4, 7, 10]) == [4.0, 7.0, 10.0]
    assert validate_buffers("5_point", [1.68, 4.01, 6.86, 9.18, 12.45]) == [1.68, 4.01, 6.86, 9.18, 12.45]


@pytest.mark.parametrize("mode,buffers", [
    ("3_point", [4, 7]),                 # wrong count
    ("3_point", [4, 7, 10, 12]),
    ("5_point", [4, 7, 10]),
    ("3_point", [7, 4, 10]),             # not ascending
    ("3_point", [4, 4, 10]),             # duplicate
    ("3_point", [0, 7, 10]),             # out of range
    ("3_point", [4, 7, 14]),
    ("3_point", [-1, 7, 10]),
    ("3_point", [4, "x", 10]),           # not a number
    ("3_point", [4, float("nan"), 10]),
    ("2_point", [4, 7]),                 # unknown mode
])
def test_validate_buffers_rejects_bad_sets(mode, buffers):
    with pytest.raises(CalibrationError):
        validate_buffers(mode, buffers)
