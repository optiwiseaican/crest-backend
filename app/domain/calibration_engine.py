"""pH calibration maths: buffer validation, piecewise-linear fit, voltage -> pH.

A calibration is a list of straight segments between consecutive buffer points.
Stored form (JSON in `calibrations.phCalCoeff`), version 2:

    {"version": 2,
     "segments": [[slope_ph_per_mv, offset_ph, v_end_mv], ...],   # ordered by voltage
     "v_min": mV, "v_max": mV,          # calibrated voltage span
     "ph_min": pH, "ph_max": pH,        # calibrated pH span
     "temperature_c": float | null}     # temperature during calibration, if measured

Older rows hold a flat list instead; `Calibration.from_stored` converts both the
flat triple list ([slope, offset, v_end] * n) and the original pair list
([slope, offset] * n) so nothing has to be recalibrated.
"""
from dataclasses import dataclass, field
import json
import logging
from typing import Dict, List, Optional, Sequence, Tuple

from ..config import settings

logger = logging.getLogger(__name__)

# Output of the amplified electrode per pH unit at 25 °C (what a 100 % slope means).
IDEAL_SLOPE_MV_PER_PH: float = float(getattr(settings, "IDEAL_SLOPE_MV_PER_PH", 234.0))
# Amplifier output expected at pH 7. Unknown for this board unless configured, so the
# offset is only reported when PH7_IDEAL_MV is set.
PH7_IDEAL_MV: Optional[float] = getattr(settings, "PH7_IDEAL_MV", None)

ISOPOTENTIAL_PH = 7.0
KELVIN = 273.15
# Two buffer points closer than this in voltage cannot be told apart from noise.
MIN_POINT_SEPARATION_MV = 1.0
# How far beyond the calibrated pH span a reading is still reported as trustworthy.
EXTRAPOLATION_MARGIN_PH = 1.0

BUFFER_COUNTS = {"3_point": 3, "5_point": 5}
DEFAULT_BUFFERS = {
    "3_point": [4.01, 7.00, 10.01],
    "5_point": [4.01, 6.86, 7.00, 9.18, 10.01],
}

# Slope quality bands, shared by the API, the UI and the printout.
SLOPE_BANDS = {
    "Excellent": {"min": 95.0, "max": 105.0},
    "Good": {"min": 90.0, "max": 110.0},
}


class CalibrationError(ValueError):
    """The supplied buffers/voltages cannot produce a usable calibration."""


def slope_status(slope_pct: Optional[float]) -> str:
    """'Excellent' (95-105 %), 'Good' (90-110 %) or 'Poor'."""
    if slope_pct is None:
        return "Poor"
    for name in ("Excellent", "Good"):
        band = SLOPE_BANDS[name]
        if band["min"] <= slope_pct <= band["max"]:
            return name
    return "Poor"


def validate_buffers(mode: str, buffers: Sequence[float]) -> List[float]:
    """Return the buffers as floats, or raise CalibrationError explaining what is wrong."""
    if mode not in BUFFER_COUNTS:
        raise CalibrationError("Mode must be '3_point' or '5_point'")
    expected = BUFFER_COUNTS[mode]
    if buffers is None or len(buffers) != expected:
        raise CalibrationError(f"{mode} calibration needs exactly {expected} buffer values")
    values: List[float] = []
    for raw in buffers:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise CalibrationError(f"Buffer value {raw!r} is not a number")
        if value != value or not (0.0 < value < 14.0):
            raise CalibrationError(f"Buffer value {raw} must be between 0 and 14 pH")
        values.append(round(value, 3))
    for lower, higher in zip(values, values[1:]):
        if higher <= lower:
            raise CalibrationError("Buffer values must be distinct and in ascending order")
    return values


@dataclass
class Calibration:
    segments: List[Tuple[float, float, float]]  # (slope pH/mV, offset pH, v_end mV), ascending voltage
    v_min: Optional[float] = None
    v_max: Optional[float] = None
    ph_min: Optional[float] = None
    ph_max: Optional[float] = None
    temperature_c: Optional[float] = None

    def to_flat(self) -> List[float]:
        """Flat [slope, offset, v_end, ...] list, the shape clients receive as `phCalCoeff`."""
        return [value for segment in self.segments for value in segment]

    def to_dict(self) -> Dict:
        return {
            "version": 2,
            "segments": [list(s) for s in self.segments],
            "v_min": self.v_min, "v_max": self.v_max,
            "ph_min": self.ph_min, "ph_max": self.ph_max,
            "temperature_c": self.temperature_c,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @staticmethod
    def from_stored(stored, temperature_c: Optional[float] = None) -> Optional["Calibration"]:
        """Parse whatever is in `calibrations.phCalCoeff`. None means 'not calibrated'."""
        if stored is None or stored == "":
            return None
        if isinstance(stored, (str, bytes)):
            try:
                stored = json.loads(stored)
            except (TypeError, ValueError):
                return None
        if isinstance(stored, dict):
            return _from_dict(stored)
        if isinstance(stored, list):
            return _from_legacy_list(stored, temperature_c)
        return None


def _from_dict(data: Dict) -> Optional[Calibration]:
    try:
        segments = [(float(s[0]), float(s[1]), float(s[2])) for s in data.get("segments", [])]
    except (TypeError, ValueError, IndexError):
        return None
    if not segments or all(s[0] == 0.0 for s in segments):
        return None

    def _num(key):
        value = data.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    return Calibration(segments=segments, v_min=_num("v_min"), v_max=_num("v_max"),
                       ph_min=_num("ph_min"), ph_max=_num("ph_max"),
                       temperature_c=_num("temperature_c"))


def _from_legacy_list(values: List, temperature_c: Optional[float]) -> Optional[Calibration]:
    try:
        coeffs = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    if not coeffs or all(c == 0.0 for c in coeffs):
        return None

    # Triples carry a voltage breakpoint in every third slot (|v| >= 1) while slopes are
    # tiny (|pH per mV| < 1); that tells a 6-value triple list from a 6-value pair list.
    looks_like_triples = len(coeffs) % 3 == 0 and all(
        abs(coeffs[i]) < 1.0 and abs(coeffs[i + 2]) >= 1.0 for i in range(0, len(coeffs), 3)
    )
    if looks_like_triples:
        segments = [(coeffs[i], coeffs[i + 1], coeffs[i + 2]) for i in range(0, len(coeffs), 3)]
    elif len(coeffs) % 2 == 0:
        # Original format: one (slope, offset) pair per segment, no breakpoints. Adjacent
        # segments meet at the shared buffer point, i.e. where the two lines intersect.
        pairs = [(coeffs[i], coeffs[i + 1]) for i in range(0, len(coeffs), 2)]
        pairs = [p for p in pairs if p[0] != 0.0]
        if not pairs:
            return None
        segments = []
        for index, (slope, offset) in enumerate(pairs):
            if index + 1 < len(pairs):
                next_slope, next_offset = pairs[index + 1]
                if next_slope == slope:
                    return None
                v_end = (next_offset - offset) / (slope - next_slope)
            else:
                v_end = float("inf")
            segments.append((slope, offset, v_end))
        if any(a[2] >= b[2] for a, b in zip(segments, segments[1:])):
            return None  # breakpoints not ascending: not a usable legacy calibration
    else:
        return None

    if all(s[0] == 0.0 for s in segments):
        return None
    v_max = segments[-1][2] if segments[-1][2] != float("inf") else None
    return Calibration(segments=segments, v_max=v_max, temperature_c=temperature_c)


@dataclass
class CalibrationResult:
    calibration: Calibration
    segment_slopes_ph_per_mv: List[float]
    slope_mv_per_ph: float          # least-squares fit over all points (signed)
    slope_pct: float                # |slope| against the ideal, in percent
    ph7_voltage_mv: float           # fitted amplifier output at pH 7
    offset_mv: Optional[float]      # ph7_voltage_mv minus the ideal, when the ideal is configured
    status: str = field(default="Poor")


@dataclass
class PhReading:
    ph: Optional[float]             # None when the result is not a physical pH (outside 0-14)
    out_of_range: bool              # beyond the calibrated span by more than the margin
    temperature_compensated: bool


class CalibrationEngine:
    """Stateless calibration maths."""

    @staticmethod
    def calculate(buffer_phs: Sequence[float], voltages_mv: Sequence[float],
                  temperature_c: Optional[float] = None) -> CalibrationResult:
        count = len(buffer_phs)
        if count < 2 or len(voltages_mv) != count:
            raise CalibrationError("Need one captured voltage per buffer (at least 2 buffers)")
        if any(v is None for v in voltages_mv):
            raise CalibrationError("Not all buffer points captured")

        points = sorted(zip((float(p) for p in buffer_phs), (float(v) for v in voltages_mv)))
        phs = [p for p, _ in points]
        volts = [v for _, v in points]

        for (ph_a, v_a), (ph_b, v_b) in zip(points, points[1:]):
            if ph_b - ph_a <= 0:
                raise CalibrationError("Buffer values must be distinct")
            if abs(v_b - v_a) < MIN_POINT_SEPARATION_MV:
                raise CalibrationError(
                    f"Buffers pH {ph_a:.2f} and pH {ph_b:.2f} gave almost the same voltage "
                    f"({v_a:.1f} mV and {v_b:.1f} mV). Check the buffers and recapture.")
        deltas = [b - a for a, b in zip(volts, volts[1:])]
        if not (all(d > 0 for d in deltas) or all(d < 0 for d in deltas)):
            raise CalibrationError(
                "Captured voltages do not rise or fall steadily with pH. "
                "A buffer was probably used out of order or a reading was unstable; recapture.")

        # Least-squares line through all points: mV = slope * pH + intercept.
        mean_ph = sum(phs) / count
        mean_v = sum(volts) / count
        denominator = sum((p - mean_ph) ** 2 for p in phs)
        slope_mv_per_ph = sum((p - mean_ph) * (v - mean_v) for p, v in points) / denominator
        intercept_mv = mean_v - slope_mv_per_ph * mean_ph
        slope_pct = abs(slope_mv_per_ph) / IDEAL_SLOPE_MV_PER_PH * 100.0
        ph7_voltage = slope_mv_per_ph * ISOPOTENTIAL_PH + intercept_mv
        offset_mv = (ph7_voltage - float(PH7_IDEAL_MV)) if PH7_IDEAL_MV is not None else None

        # Piecewise segments for conversion, ordered by voltage.
        by_voltage = sorted(zip(volts, phs))
        segments: List[Tuple[float, float, float]] = []
        for (v_a, ph_a), (v_b, ph_b) in zip(by_voltage, by_voltage[1:]):
            slope = (ph_b - ph_a) / (v_b - v_a)
            segments.append((slope, ph_a - slope * v_a, v_b))

        calibration = Calibration(
            segments=segments,
            v_min=by_voltage[0][0], v_max=by_voltage[-1][0],
            ph_min=phs[0], ph_max=phs[-1],
            temperature_c=temperature_c,
        )
        return CalibrationResult(
            calibration=calibration,
            segment_slopes_ph_per_mv=[s[0] for s in segments],
            slope_mv_per_ph=slope_mv_per_ph,
            slope_pct=slope_pct,
            ph7_voltage_mv=ph7_voltage,
            offset_mv=offset_mv,
            status=slope_status(slope_pct),
        )

    @staticmethod
    def voltage_to_ph(voltage_mv: float, calibration: Optional[Calibration],
                      temperature_c: Optional[float] = None) -> PhReading:
        """Convert a voltage to pH. Never invents a value: no calibration -> ph None.

        `temperature_c` must be a real measurement (pass None for a fallback value);
        when both it and the calibration temperature are known, the Nernst slope
        correction around the isopotential point (pH 7) is applied.
        """
        if calibration is None or not calibration.segments:
            return PhReading(ph=None, out_of_range=False, temperature_compensated=False)

        segments = calibration.segments
        chosen = segments[-1]
        for segment in segments:
            if voltage_mv <= segment[2]:
                chosen = segment
                break
        ph = chosen[0] * voltage_mv + chosen[1]

        compensated = False
        cal_temp = calibration.temperature_c
        if temperature_c is not None and cal_temp is not None:
            ratio = (cal_temp + KELVIN) / (temperature_c + KELVIN)
            ph = ISOPOTENTIAL_PH + (ph - ISOPOTENTIAL_PH) * ratio
            compensated = True

        out_of_range = False
        if calibration.ph_min is not None and calibration.ph_max is not None:
            out_of_range = not (calibration.ph_min - EXTRAPOLATION_MARGIN_PH
                                <= ph <= calibration.ph_max + EXTRAPOLATION_MARGIN_PH)
        if not (0.0 <= ph <= 14.0):
            return PhReading(ph=None, out_of_range=True, temperature_compensated=compensated)
        return PhReading(ph=ph, out_of_range=out_of_range, temperature_compensated=compensated)
