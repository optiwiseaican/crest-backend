"""Sensor registry helpers: the configured pH sensors, hardware scan and re-wiring.

The instrument has a fixed set of sensors (settings.SENSOR_IDS). A scan reports which
ADC inputs respond and updates the matching rows; it never invents extra sensors.
"""
import asyncio
import logging
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

import aiosqlite

from ..config import settings
from ..domain.real_adc import (
    VALID_ADC_ADDRESSES, VALID_ADC_CHANNELS, format_adc_address, get_real_adc,
    hardware_port_name, parse_hardware_port,
)

logger = logging.getLogger(__name__)

# Same electrode signal limits the sensor loop uses.
MIN_VALID_MV = 0.5
MAX_VALID_MV = 4100.0
_LOCAL_NOW_SQL = "STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')"


class SensorError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class DetectedInput:
    """One ADC input that produced a plausible electrode voltage."""
    adc_address: str
    adc_channel: int
    hardware_port: str
    voltage_mv: float


def _placeholders() -> str:
    return ",".join("?" * len(settings.SENSOR_IDS))


def _scan_blocking() -> List[DetectedInput]:
    adc = get_real_adc()
    found: List[DetectedInput] = []
    if not adc.is_available():
        return found
    for address in VALID_ADC_ADDRESSES:
        if not adc.is_chip_present(address):
            continue
        for channel in VALID_ADC_CHANNELS:
            samples = adc.read_samples_mv(address, channel, 2)
            if not samples:
                continue
            voltage = sum(samples) / len(samples)
            if MIN_VALID_MV <= voltage <= MAX_VALID_MV:
                found.append(DetectedInput(format_adc_address(address), channel,
                                           hardware_port_name(address, channel), round(voltage, 2)))
    return found


class SensorManager:
    async def scan_hardware(self) -> List[DetectedInput]:
        """Probe every ADS1115 address/channel (in a worker thread; shares the loop's bus lock)."""
        return await asyncio.to_thread(_scan_blocking)

    async def get_all_sensors(self, db: aiosqlite.Connection) -> List[Dict]:
        cursor = await db.execute(f"""
            SELECT s.*, c.timestamp AS last_calibration_date, c.slope_average AS last_slope
            FROM sensors s
            LEFT JOIN calibrations c ON s.last_calibration_id = c.id
            WHERE s.is_active = 1 AND s.sensor_id IN ({_placeholders()})
            ORDER BY s.sensor_id
        """, list(settings.SENSOR_IDS))
        return [dict(row) for row in await cursor.fetchall()]

    async def get_sensor(self, db: aiosqlite.Connection, sensor_id: str) -> Dict:
        cursor = await db.execute("SELECT * FROM sensors WHERE sensor_id = ?", (sensor_id,))
        row = await cursor.fetchone()
        if not row or sensor_id not in settings.SENSOR_IDS:
            raise SensorError(f"Sensor {sensor_id} not found", 404)
        return dict(row)

    async def apply_scan(self, db: aiosqlite.Connection, detected: List[DetectedInput]) -> List[Dict]:
        """Mark each configured sensor connected/offline according to the scan result."""
        responding = {(d.adc_address.lower(), d.adc_channel): d for d in detected}
        results = []
        for sensor in await self.get_all_sensors(db):
            key = ((sensor.get("adc_address") or "").lower(), sensor.get("adc_channel"))
            hit = responding.get(key)
            status = "connected" if hit else "offline"
            await db.execute(f"""
                UPDATE sensors
                SET connection_status = ?,
                    last_seen_at = CASE WHEN ? = 'connected' THEN {_LOCAL_NOW_SQL} ELSE last_seen_at END
                WHERE sensor_id = ?
            """, (status, status, sensor["sensor_id"]))
            results.append({
                "sensor_id": sensor["sensor_id"],
                "friendly_name": sensor.get("friendly_name"),
                "hardware_port": sensor.get("hardware_port"),
                "detected": hit is not None,
                "voltage_mv": hit.voltage_mv if hit else None,
                "connection_status": status,
            })
        await db.commit()
        return results

    @staticmethod
    def unassigned_inputs(detected: List[DetectedInput], sensors: List[Dict]) -> List[Dict]:
        used = {((s.get("adc_address") or "").lower(), s.get("adc_channel")) for s in sensors}
        return [asdict(d) for d in detected if (d.adc_address.lower(), d.adc_channel) not in used]

    async def update_friendly_name(self, db: aiosqlite.Connection, sensor_id: str,
                                   friendly_name: Optional[str]) -> Optional[str]:
        """Rename a sensor. Returns the previous name."""
        sensor = await self.get_sensor(db, sensor_id)
        name = (friendly_name or "").strip() or None
        if name and len(name) > 60:
            raise SensorError("Name is too long (60 characters at most)")
        await db.execute("UPDATE sensors SET friendly_name = ? WHERE sensor_id = ?", (name, sensor_id))
        await db.commit()
        return sensor.get("friendly_name")

    async def remap_sensor(self, db: aiosqlite.Connection, sensor_id: str, new_port: str,
                           reason: str, user_id: int) -> Dict:
        """Point a sensor at another ADC input, e.g. 'I2C-0x48-A1'."""
        sensor = await self.get_sensor(db, sensor_id)
        parsed = parse_hardware_port(new_port)
        if parsed is None:
            raise SensorError(
                "Port must look like I2C-0x48-A0 (address 0x48-0x4B, channel A0-A3)")
        address, channel = parsed
        port = hardware_port_name(address, channel)
        address_text = format_adc_address(address)

        cursor = await db.execute("""
            SELECT sensor_id FROM sensors
            WHERE is_active = 1 AND sensor_id != ? AND LOWER(adc_address) = LOWER(?) AND adc_channel = ?
        """, (sensor_id, address_text, channel))
        clash = await cursor.fetchone()
        if clash:
            raise SensorError(f"{port} is already used by sensor {clash[0]}", 409)

        old_port = sensor.get("hardware_port")
        try:
            await db.execute("""
                UPDATE sensors SET hardware_port = ?, adc_address = ?, adc_channel = ?
                WHERE sensor_id = ?
            """, (port, address_text, channel, sensor_id))
            await db.execute("""
                INSERT INTO sensor_mapping_history (sensor_id, old_port, new_port, mapped_by, reason)
                VALUES (?, ?, ?, ?, ?)
            """, (sensor_id, old_port, port, user_id, reason))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        logger.info("Sensor %s remapped: %s -> %s", sensor_id, old_port, port)
        return {"sensor_id": sensor_id, "old_port": old_port, "new_port": port}
