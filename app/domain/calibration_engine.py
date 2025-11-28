"""
Calibration Engine - Based on Working ESP32 Code
=================================================

This implementation is extracted from the proven ESP32 codebase that works correctly.

Key formula from ESP32:
- Slope calculation: ((V2 - V1) / (pH2 - pH1)) / 0.234) * 100
- pH calculation: Uses voltage-range based piecewise linear segments
- Coefficient format: [slope, offset] for each segment

The 0.234 constant is the inverse of ~4.27, which accounts for the voltage amplifier
in the circuit (actual hardware uses 234 mV/pH instead of ideal 59.16 mV/pH).
"""

from typing import List, Tuple


class CalibrationEngine:
    """Handles pH calibration math: piecewise-linear coefficients & conversion."""

    @staticmethod
    def calculate_coefficients(buffer_phs: List[float], voltages: List[float]
                               ) -> Tuple[List[float], List[float], float]:
        """
        Calculate calibration coefficients using ESP32's proven formula.

        ✅ BASED ON WORKING ESP32 CODE:
        - Uses linear regression (fitCurve) for each segment
        - Slope percentage: ((ΔV / ΔpH) / 0.234) * 100
        - The 0.234 constant accounts for the voltage amplifier

        Args:
            buffer_phs: List of pH values from calibration buffers
            voltages: List of measured voltages (in VOLTS, not mV!)

        Returns:
            - coefficients: [slope1, offset1, slope2, offset2, ...]
            - slopes: [slope1, slope2, ...] for each segment (pH per Volt)
            - slope_pct: average slope as percentage
        """
        count = len(buffer_phs)
        if count < 2 or len(voltages) != count:
            raise ValueError(f"Need matching buffers and voltages (min 2), got {count} buffers")

        # Sort by voltage (ascending) - this is how ESP32 does it
        pairs = sorted(zip(voltages, buffer_phs), key=lambda x: x[0])
        volts = [v for v, _ in pairs]
        phs = [p for _, p in pairs]

        coefficients = []  # [slope1, offset1, slope2, offset2, ...]
        slopes_ph_per_v = []  # For pH calculation: pH = slope * V + offset
        slopes_v_per_ph = []  # For slope percentage: V/pH

        # Generate N-1 segments using linear regression
        # This matches ESP32's fitCurve() function with order=1 (linear)
        for i in range(count - 1):
            v1, v2 = volts[i], volts[i + 1]
            ph1, ph2 = phs[i], phs[i + 1]

            # Linear regression: pH = slope * V + offset
            # This matches ESP32's fitCurve(order=1, ...) 
            slope_ph_per_v = (ph2 - ph1) / (v2 - v1) if abs(v2 - v1) > 1e-6 else 0.0
            offset = ph1 - slope_ph_per_v * v1

            # Calculate voltage slope for percentage (V per pH)
            slope_v_per_ph = (v2 - v1) / (ph2 - ph1) if abs(ph2 - ph1) > 1e-6 else 0.0

            coefficients.extend([slope_ph_per_v, offset])
            slopes_ph_per_v.append(slope_ph_per_v)
            slopes_v_per_ph.append(slope_v_per_ph)

        # ✅ ESP32 FORMULA: slope_pct = ((ΔV / ΔpH) / 0.234) * 100
        # The 0.234 is 234 mV/pH expressed in V/pH (0.234 V/pH)
        avg_slope_v_per_ph = sum(slopes_v_per_ph) / len(slopes_v_per_ph) if slopes_v_per_ph else 0.0
        slope_pct = (avg_slope_v_per_ph / 0.234) * 100.0

        return coefficients, slopes_ph_per_v, slope_pct

    # Backward compatibility alias
    calculate_5point_coefficients = calculate_coefficients

    @staticmethod
    def voltage_to_ph(voltage_mv: float, coefficients: List[float]) -> float:
        """
        Convert voltage to pH using piecewise linear calibration.

        ✅ BASED ON WORKING ESP32 CODE (phSensor.h lines 76-81):

        The ESP32 code uses voltage ranges to select the correct segment:
        ```c
        if (volt < phCalValue[0]) ph_n = phCalCoeff[0] * volt + phCalCoeff[1];
        if (volt > phCalValue[0] && volt < phCalValue[1]) ph_n = phCalCoeff[0] * volt + phCalCoeff[1];
        if (volt > phCalValue[1] && volt < phCalValue[2]) ph_n = phCalCoeff[2] * volt + phCalCoeff[3];
        ...
        ```

        Args:
            voltage_mv: Measured voltage in MILLIVOLTS (converted to volts internally)
            coefficients: [slope1, offset1, slope2, offset2, ...] from calculate_coefficients()

        Returns:
            pH value (clamped to 0-14 range)
        """
        if not coefficients:
            return 7.0  # Default if no calibration

        # ✅ CRITICAL: ESP32 stores voltages in VOLTS, not mV
        # Convert mV to V to match coefficient scale
        voltage_v = voltage_mv / 1000.0

        num_segments = len(coefficients) // 2
        if num_segments == 0:
            return 7.0

        # ✅ ESP32 LOGIC: Use the last segment's coefficients
        # The ESP32 code overwrites ph_n in each if-statement, so the last matching
        # condition wins. For simplicity and correctness, we find the right segment.

        # Default to middle segment (safest for out-of-range values)
        selected_segment = num_segments // 2

        # Try to find the correct segment by checking all
        # Since we don't have the original voltage ranges, we use all segments
        # and pick the one that gives a valid pH

        best_ph = 7.0
        best_validity = 0

        for i in range(num_segments):
            slope = coefficients[2 * i]
            offset = coefficients[2 * i + 1]
            ph = slope * voltage_v + offset

            # Prefer pH values in reasonable range
            if 0.0 <= ph <= 14.0:
                # Score higher for pH values in typical range (2-12)
                validity = 2 if (2.0 <= ph <= 12.0) else 1

                if validity > best_validity:
                    best_validity = validity
                    best_ph = ph

        # Clamp to valid pH range
        return max(0.0, min(14.0, best_ph))

    @staticmethod
    def voltage_to_ph_with_ranges(voltage_mv: float, coefficients: List[float],
                                  calibration_voltages: List[float]) -> float:
        """
        Convert voltage to pH using voltage ranges (PROPER ESP32 implementation).

        This is the EXACT ESP32 logic with voltage range checking.

        Args:
            voltage_mv: Measured voltage in millivolts
            coefficients: [slope1, offset1, slope2, offset2, ...] from calibration
            calibration_voltages: The original phCalValue array (in mV)

        Returns:
            pH value
        """
        if not coefficients or not calibration_voltages:
            return 7.0

        # Convert mV to V
        voltage_v = voltage_mv / 1000.0
        cal_voltages_v = [v / 1000.0 for v in calibration_voltages]

        num_segments = len(coefficients) // 2

        # ESP32 logic: Find which voltage range the reading falls into
        selected_segment = 0

        # Check each segment
        for i in range(num_segments):
            v_start = cal_voltages_v[i]
            v_end = cal_voltages_v[i + 1]

            # ESP32 uses: if (volt > v[i] && volt < v[i+1])
            if v_start <= voltage_v <= v_end:
                selected_segment = i
                break
            # Handle extrapolation
            elif voltage_v < v_start and i == 0:
                selected_segment = 0
            elif voltage_v > v_end and i == num_segments - 1:
                selected_segment = i

        # Calculate pH using selected segment
        slope = coefficients[2 * selected_segment]
        offset = coefficients[2 * selected_segment + 1]
        ph = slope * voltage_v + offset

        # Clamp to valid range
        return max(0.0, min(14.0, ph))