import random

class DummyVoltageGenerator:
    VOLTAGE_MAP = {
        4.01: -180.0,
        6.86: -135.0,
        7.00: -127.0,
        9.18:   12.0,
        10.01:  60.0,
    }

    @classmethod
    def get_voltage_for_buffer(cls, buffer_ph: float, noise_level: float = 2.0) -> float:
        base = cls.VOLTAGE_MAP.get(buffer_ph, -127.0)
        return base + random.uniform(-noise_level, noise_level)
