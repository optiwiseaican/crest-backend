"""
Calibration Engine - ROBUST VERSION
====================================

CRITICAL FIX: Proper voltage-range based segment selection.

The problem with previous versions:
- Tried all segments and picked "best valid pH"
- This caused 8-20% errors even at calibration points!

The solution:
- Store voltage ranges with coefficients
- Select segment based on WHERE the voltage falls
- This is how ESP32 does it (and it works perfectly)
"""

from typing import List, Tuple


class CalibrationEngine:
    """Handles pH calibration math: piecewise-linear coefficients & conversion."""

    @staticmethod
    def calculate_coefficients(buffer_phs: List[float], voltages: List[float]
                               ) -> Tuple[List[float], List[float], float]:
        """
        Calculate calibration coefficients with voltage ranges.

        NEW FORMAT: Stores voltage breakpoints for proper segment selection.

        Args:
            buffer_phs: List of pH values [1.68, 4.01, 7.01, 10.01, 12.0]
            voltages: List of voltages in MILLIVOLTS [752, 1243, 1983, 2594, 3141]

        Returns:
            - coefficients: [slope1, offset1, v1_end, slope2, offset2, v2_end, ...]
                          Each segment has 3 values: slope, offset, end_voltage
            - slopes: [slope1, slope2, ...] (pH per mV)
            - slope_pct: average slope percentage
        """
        count = len(buffer_phs)
        if count < 2 or len(voltages) != count:
            raise ValueError(f"Need matching buffers and voltages (min 2), got {count} buffers")

        # Sort by voltage (ascending)
        pairs = sorted(zip(voltages, buffer_phs), key=lambda x: x[0])
        volts = [v for v, _ in pairs]
        phs = [p for _, p in pairs]

        # ✅ NEW FORMAT: [slope, offset, v_end] for each segment
        coefficients = []
        slopes_ph_per_mv = []
        slopes_mv_per_ph = []

        # Generate N-1 segments with voltage breakpoints
        for i in range(count - 1):
            v1, v2 = volts[i], volts[i + 1]
            ph1, ph2 = phs[i], phs[i + 1]

            # Linear regression: pH = slope * mV + offset
            slope_ph_per_mv = (ph2 - ph1) / (v2 - v1) if abs(v2 - v1) > 1e-6 else 0.0
            offset = ph1 - slope_ph_per_mv * v1

            # Voltage slope for percentage
            slope_mv_per_ph = (v2 - v1) / (ph2 - ph1) if abs(ph2 - ph1) > 1e-6 else 0.0

            # ✅ CRITICAL: Store end voltage for range checking
            coefficients.extend([slope_ph_per_mv, offset, v2])
            slopes_ph_per_mv.append(slope_ph_per_mv)
            slopes_mv_per_ph.append(slope_mv_per_ph)

        # Slope percentage calculation
        ideal_slope_mv_per_ph = 234.0  # mV per pH (amplified electrode)
        avg_slope_mv_per_ph = sum(slopes_mv_per_ph) / len(slopes_mv_per_ph) if slopes_mv_per_ph else 0.0
        slope_pct = (avg_slope_mv_per_ph / ideal_slope_mv_per_ph) * 100.0

        return coefficients, slopes_ph_per_mv, slope_pct

    # Backward compatibility alias
    calculate_5point_coefficients = calculate_coefficients

    @staticmethod
    def voltage_to_ph(voltage_mv: float, coefficients: List[float]) -> float:
        """
        Convert voltage to pH using PROPER voltage-range based segment selection.

        ✅ ROBUST IMPLEMENTATION:
        - Detects coefficient format (2-value old vs 3-value new)
        - Uses voltage ranges to select CORRECT segment
        - Gives 0% error at calibration points

        Coefficient formats:
        - NEW: [slope1, offset1, v1_end, slope2, offset2, v2_end, ...]
        - OLD: [slope1, offset1, slope2, offset2, ...] (backward compatibility)

        Args:
            voltage_mv: Measured voltage in millivolts
            coefficients: Calibration coefficients

        Returns:
            pH value (clamped to 0-14 range)
        """
        if not coefficients:
            return 7.0

        # Detect coefficient format
        if len(coefficients) % 3 == 0:
            # ✅ NEW FORMAT with voltage ranges (3 values per segment)
            return CalibrationEngine._voltage_to_ph_with_ranges(voltage_mv, coefficients)
        else:
            # OLD FORMAT without voltage ranges (2 values per segment)
            # Falls back to "best valid pH" method (less accurate)
            return CalibrationEngine._voltage_to_ph_legacy(voltage_mv, coefficients)

    @staticmethod
    def _voltage_to_ph_with_ranges(voltage_mv: float, coefficients: List[float]) -> float:
        """
        PROPER IMPLEMENTATION: Uses voltage ranges like ESP32.

        Coefficient format: [slope1, offset1, v1_end, slope2, offset2, v2_end, ...]
        """
        num_segments = len(coefficients) // 3
        if num_segments == 0:
            return 7.0

        # Find the correct segment based on voltage range
        selected_segment = 0

        for i in range(num_segments):
            slope = coefficients[3 * i]
            offset = coefficients[3 * i + 1]
            v_end = coefficients[3 * i + 2]

            # Voltage range for this segment
            v_start = 0.0 if i == 0 else coefficients[3 * (i - 1) + 2]

            # ESP32 logic: if (volt > v_start && volt <= v_end)
            if v_start < voltage_mv <= v_end:
                selected_segment = i
                break
            # Handle extrapolation below first segment
            elif voltage_mv <= v_start and i == 0:
                selected_segment = 0
            # Handle extrapolation above last segment
            elif voltage_mv > v_end and i == num_segments - 1:
                selected_segment = i

        # Calculate pH using the correct segment
        slope = coefficients[3 * selected_segment]
        offset = coefficients[3 * selected_segment + 1]
        ph = slope * voltage_mv + offset

        # Clamp to valid pH range
        return max(0.0, min(14.0, ph))

    @staticmethod
    def _voltage_to_ph_legacy(voltage_mv: float, coefficients: List[float]) -> float:
        """
        LEGACY: Old method without voltage ranges.
        Less accurate but kept for backward compatibility.
        """
        num_segments = len(coefficients) // 2
        if num_segments == 0:
            return 7.0

        # Try all segments and pick the one giving most reasonable pH
        best_ph = 7.0
        best_validity = 0

        for i in range(num_segments):
            slope = coefficients[2 * i]
            offset = coefficients[2 * i + 1]
            ph = slope * voltage_mv + offset

            if 0.0 <= ph <= 14.0:
                validity = 2 if (2.0 <= ph <= 12.0) else 1
                if validity > best_validity:
                    best_validity = validity
                    best_ph = ph

        return max(0.0, min(14.0, best_ph))