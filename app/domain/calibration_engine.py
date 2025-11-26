from typing import List, Tuple


class CalibrationEngine:
    """Handles pH calibration math: piecewise-linear coefficients & conversion."""

    @staticmethod
    def calculate_coefficients2(buffer_phs: List[float], voltages: List[float]
                               ) -> Tuple[List[float], List[float], float, List[float]]:
        """Generic calculator for N-point calibration"""
        count = len(buffer_phs)
        if count < 2 or len(voltages) != count:
            raise ValueError(f"Need matching buffers and voltages (min 2), got {count} buffers")

        # Sort by pH (ascending)
        pairs = sorted(zip(buffer_phs, voltages), key=lambda x: x[0])
        phs = [p for p, _ in pairs]
        volts = [v for _, v in pairs]

        coefficients = []  # [slope1, offset1, slope2, offset2, ...]
        slopes = []
        voltage_ranges = []  # ✅ NEW: Store voltage breakpoints

        # Generate N-1 segments
        for i in range(count - 1):
            ph1, ph2 = phs[i], phs[i + 1]
            v1, v2 = volts[i], volts[i + 1]

            # Avoid division by zero
            slope = 0.0 if abs(v2 - v1) < 1e-3 else (ph2 - ph1) / (v2 - v1)
            offset = ph1 - slope * v1

            coefficients.extend([slope, offset])
            slopes.append(slope)
            voltage_ranges.append(v1)  # ✅ Store start voltage of this segment

        voltage_ranges.append(volts[-1])  # ✅ Add final voltage

        ideal_slope = 0.0169  # Approx slope at 25C
        avg = sum(slopes) / len(slopes) if slopes else 0.0
        pct = (avg / ideal_slope) * 100.0 if ideal_slope else 0.0

        return coefficients, slopes, pct, voltage_ranges  # ✅ Return voltage ranges

    @staticmethod
    def calculate_coefficients(buffer_phs: List[float], voltages: List[float]
                               ) -> Tuple[List[float], List[float], float]:
        """Generic calculator for N-point calibration"""
        count = len(buffer_phs)
        if count < 2 or len(voltages) != count:
            raise ValueError(f"Need matching buffers and voltages (min 2), got {count} buffers")

        # Sort by pH (ascending)
        pairs = sorted(zip(buffer_phs, voltages), key=lambda x: x[0])
        phs = [p for p, _ in pairs]
        volts = [v for _, v in pairs]

        coefficients = []  # [slope1, offset1, slope2, offset2, ...]
        slopes = []

        # Generate N-1 segments
        for i in range(count - 1):
            ph1, ph2 = phs[i], phs[i + 1]
            v1, v2 = volts[i], volts[i + 1]

            # Avoid division by zero
            slope = 0.0 if abs(v2 - v1) < 1e-3 else (ph2 - ph1) / (v2 - v1)
            offset = ph1 - slope * v1

            coefficients.extend([slope, offset])
            slopes.append(slope)

        ideal_slope = 0.0169  # Approx slope at 25C
        avg = sum(slopes) / len(slopes) if slopes else 0.0
        pct = (avg / ideal_slope) * 100.0 if ideal_slope else 0.0

        return coefficients, slopes, pct

    # Alias for backward compatibility if needed, though service should use new name
    calculate_5point_coefficients = calculate_coefficients

    @staticmethod
    def voltage_to_ph(voltage_mv: float, coefficients: List[float]) -> float:
        num_segments = len(coefficients) // 2
        if num_segments == 0:
            return 7.0

        # Iterate segments to find the best fit
        # Note: This logic assumes coefficients are sorted by pH ranges implicitly
        # A more robust approach checks voltage ranges, but strictly following previous logic:

        calculated_ph = 7.0

        # Try all segments, clamp results. Real implementations often check which voltage range
        # the input falls into, but piecewise linear often just tries to find a valid pH within range 0-14.
        for i in range(num_segments):
            m = coefficients[2 * i]
            c = coefficients[2 * i + 1]
            ph = m * voltage_mv + c

            # If valid pH, return it. Prioritize ranges.
            if 0.0 <= ph <= 14.0:
                return max(0.0, min(14.0, ph))

        # Fallback to the last calculated if none strictly in 0-14 (or middle segment)
        # Using the middle segment is often safest for extrapolation
        mid = num_segments // 2
        m = coefficients[2 * mid]
        c = coefficients[2 * mid + 1]
        return m * voltage_mv + c