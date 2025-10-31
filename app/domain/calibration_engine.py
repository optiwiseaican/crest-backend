from typing import List, Tuple

class CalibrationEngine:
    """Handles pH calibration math: piecewise-linear coefficients & conversion."""

    @staticmethod
    def calculate_5point_coefficients(buffer_phs: List[float], voltages: List[float]
                                      ) -> Tuple[List[float], List[float], float]:
        if len(buffer_phs) != 5 or len(voltages) != 5:
            raise ValueError("Need exactly 5 buffer points")
        pairs = sorted(zip(buffer_phs, voltages), key=lambda x: x[0])
        phs = [p for p, _ in pairs]; volts = [v for _, v in pairs]

        coefficients, slopes = [], []
        for i in range(4):
            ph1, ph2 = phs[i], phs[i+1]; v1, v2 = volts[i], volts[i+1]
            slope = 0.0 if abs(v2 - v1) < 1e-3 else (ph2 - ph1) / (v2 - v1)
            offset = ph1 - slope * v1
            coefficients.extend([slope, offset]); slopes.append(slope)

        ideal_slope = 0.0169
        avg = sum(slopes)/len(slopes)
        pct = (avg/ideal_slope)*100.0 if ideal_slope else 0.0
        return coefficients, slopes, pct

    @staticmethod
    def voltage_to_ph(voltage_mv: float, coefficients: List[float]) -> float:
        if len(coefficients) != 8:
            return 7.0
        # choose the first segment that yields a valid pH
        for i in range(4):
            m = coefficients[2*i]; c = coefficients[2*i+1]
            ph = m * voltage_mv + c
            if 0.0 <= ph <= 14.0:
                return max(0.0, min(14.0, ph))
        return 7.0