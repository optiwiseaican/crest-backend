"""
Calibration Engine - FINAL CORRECTED VERSION
=============================================

Based on ESP32 code but adapted for backend's mV units.

Key insight: Backend stores voltages in mV, not V like ESP32.
So we need to use 234 mV/pH (not 0.234 V/pH) for slope calculation.
"""

from typing import List, Tuple


class CalibrationEngine:
    """Handles pH calibration math: piecewise-linear coefficients & conversion."""

    @staticmethod
    def calculate_coefficients(buffer_phs: List[float], voltages: List[float]
                               ) -> Tuple[List[float], List[float], float]:
        """
        Calculate calibration coefficients.

        ✅ CORRECTED: Works with voltages in MILLIVOLTS (mV) like backend uses.

        ESP32 formula: slope_pct = ((ΔV / ΔpH) / 0.234) * 100
        But ESP32 uses VOLTS, backend uses MILLIVOLTS.

        So for mV: slope_pct = ((ΔmV / ΔpH) / 234) * 100

        Args:
            buffer_phs: List of pH values [1.68, 4.01, 7.01, 10.01, 12.0]
            voltages: List of voltages in MILLIVOLTS [755, 1235, 1992, 2593, 3155]

        Returns:
            - coefficients: [slope1, offset1, slope2, offset2, ...]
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

        coefficients = []  # [slope1, offset1, slope2, offset2, ...]
        slopes_ph_per_mv = []  # For pH calculation: pH = slope * mV + offset
        slopes_mv_per_ph = []  # For slope percentage: mV/pH

        # Generate N-1 segments
        for i in range(count - 1):
            v1, v2 = volts[i], volts[i + 1]
            ph1, ph2 = phs[i], phs[i + 1]

            # Calculate slope for pH calculation: ΔpH / ΔmV (pH per mV)
            slope_ph_per_mv = (ph2 - ph1) / (v2 - v1) if abs(v2 - v1) > 1e-6 else 0.0
            offset = ph1 - slope_ph_per_mv * v1

            # Calculate voltage slope for percentage: ΔmV / ΔpH (mV per pH)
            slope_mv_per_ph = (v2 - v1) / (ph2 - ph1) if abs(ph2 - ph1) > 1e-6 else 0.0

            coefficients.extend([slope_ph_per_mv, offset])
            slopes_ph_per_mv.append(slope_ph_per_mv)
            slopes_mv_per_ph.append(slope_mv_per_ph)

        # ✅ CRITICAL FIX: Use 234 mV/pH (not 0.234 V/pH) since we work in mV
        # ESP32: ((ΔV / ΔpH) / 0.234) * 100 where V is in volts
        # Backend: ((ΔmV / ΔpH) / 234) * 100 where mV is in millivolts
        ideal_slope_mv_per_ph = 234.0  # mV per pH (4x amplified from 59.16 mV/pH)
        avg_slope_mv_per_ph = sum(slopes_mv_per_ph) / len(slopes_mv_per_ph) if slopes_mv_per_ph else 0.0
        slope_pct = (avg_slope_mv_per_ph / ideal_slope_mv_per_ph) * 100.0

        return coefficients, slopes_ph_per_mv, slope_pct

    # Backward compatibility alias
    calculate_5point_coefficients = calculate_coefficients

    @staticmethod
    def voltage_to_ph(voltage_mv: float, coefficients: List[float]) -> float:
        """
        Convert voltage to pH using piecewise linear calibration.

        Args:
            voltage_mv: Measured voltage in millivolts
            coefficients: [slope1, offset1, slope2, offset2, ...]

        Returns:
            pH value (clamped to 0-14 range)
        """
        if not coefficients:
            return 7.0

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

            # Prefer pH values in reasonable range
            if 0.0 <= ph <= 14.0:
                validity = 2 if (2.0 <= ph <= 12.0) else 1
                if validity > best_validity:
                    best_validity = validity
                    best_ph = ph

        return max(0.0, min(14.0, best_ph))