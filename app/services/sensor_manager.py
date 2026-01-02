import aiosqlite
import hashlib
import logging
from typing import List, Optional, Dict
from datetime import datetime
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class DetectedSensor:
    """Sensor detected on hardware"""
    adc_address: str
    adc_channel: int
    hardware_port: str
    voltage_mv: float
    is_responding: bool


class SensorManager:
    """Manages multiple pH sensors with auto-detection"""

    def __init__(self):
        self.adc_addresses = [0x48, 0x49, 0x4A, 0x4B, 0x4C]  # 5 ADC support

    async def scan_hardware(self) -> List[DetectedSensor]:
        """
        Scan I2C bus for all ADS1115 chips and detect connected sensors
        Returns: List of detected sensors with hardware info
        """
        from ..domain.real_adc import REAL_ADC_AVAILABLE

        if not REAL_ADC_AVAILABLE:
            logger.warning("Real ADC not available, cannot scan hardware")
            return []

        detected = []

        for addr in self.adc_addresses:
            try:
                # Try to initialize ADC at this address
                if not self._is_adc_present(addr):
                    continue

                logger.info(f"✅ ADC found at address {hex(addr)}")

                # Scan channels A0-A3
                for channel in [0, 1, 2, 3]:
                    try:
                        voltage = self._read_voltage(addr, channel)

                        if self._is_sensor_connected(voltage):
                            hardware_port = f"I2C-{hex(addr)}-A{channel}"
                            logger.info(f"✅ Sensor detected: {hardware_port} ({voltage:.2f}mV)")

                            detected.append(DetectedSensor(
                                adc_address=hex(addr),
                                adc_channel=channel,
                                hardware_port=hardware_port,
                                voltage_mv=voltage,
                                is_responding=True
                            ))
                    except Exception as e:
                        logger.debug(f"Channel {channel} on {hex(addr)}: {e}")
                        continue

            except Exception as e:
                logger.debug(f"ADC {hex(addr)} not present: {e}")
                continue

        logger.info(f"📊 Hardware scan complete: {len(detected)} sensors detected")
        return detected

    def _is_adc_present(self, address: int) -> bool:
        """Check if ADC chip is present at I2C address"""
        try:
            import board
            import busio
            import adafruit_ads1x15.ads1115 as ADS

            i2c = busio.I2C(board.SCL, board.SDA)
            adc = ADS.ADS1115(i2c, address=address)
            adc.gain = 1

            # Try a test read
            from adafruit_ads1x15.analog_in import AnalogIn
            test_channel = AnalogIn(adc, 0)
            _ = test_channel.voltage

            return True
        except Exception as e:
            logger.debug(f"ADC {hex(address)} not present: {e}")
            return False

    def _read_voltage(self, adc_address: int, channel: int) -> float:
        """Read voltage from specific ADC address and channel"""
        try:
            import board
            import busio
            import adafruit_ads1x15.ads1115 as ADS
            from adafruit_ads1x15.analog_in import AnalogIn
            import time

            i2c = busio.I2C(board.SCL, board.SDA)
            adc = ADS.ADS1115(i2c, address=adc_address)
            adc.gain = 1
            adc.data_rate = 16

            chan = AnalogIn(adc, channel)

            # Average 5 samples
            total = 0.0
            for _ in range(5):
                total += chan.voltage
                time.sleep(0.005)

            voltage_mv = (total / 5) * 1000.0
            return voltage_mv

        except Exception as e:
            logger.error(f"Error reading voltage from {hex(adc_address)} channel {channel}: {e}")
            raise

    def _is_sensor_connected(self, voltage_mv: float) -> bool:
        """Check if voltage indicates a real sensor (not open circuit or short)"""
        # Valid range: 10mV to 4000mV (excluding near-zero and rail voltages)
        return 10.0 < voltage_mv < 4000.0

    async def match_or_create_sensor(
            self,
            detected: DetectedSensor,
            db: aiosqlite.Connection
    ) -> Dict:
        """
        Match detected sensor to existing ID or create new one

        Logic:
        1. Check if port already mapped → use existing sensor_id
        2. Check calibration fingerprint match → auto-remap to existing sensor
        3. No match → create new sensor with auto-generated ID
        """
        # Step 1: Check existing port mapping
        existing = await self._get_sensor_by_port(db, detected.hardware_port)
        if existing:
            await self._update_last_seen(db, existing["sensor_id"])
            await self._update_connection_status(db, existing["sensor_id"], "connected")
            return existing

        # Step 2: Check if any disconnected sensor can be auto-mapped (calibration fingerprint)
        # For now, skip this - implement in Phase 2

        # Step 3: Create new sensor
        new_sensor_id = await self._generate_sensor_id(db, detected.adc_address)
        return await self._create_sensor(db, new_sensor_id, detected)

    async def _get_sensor_by_port(self, db: aiosqlite.Connection, hardware_port: str) -> Optional[Dict]:
        """Get sensor by hardware port"""
        cursor = await db.execute(
            "SELECT * FROM sensors WHERE hardware_port = ?",
            (hardware_port,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def _update_last_seen(self, db: aiosqlite.Connection, sensor_id: str):
        """Update last seen timestamp"""
        await db.execute(
            "UPDATE sensors SET last_seen_at = CURRENT_TIMESTAMP WHERE sensor_id = ?",
            (sensor_id,)
        )
        await db.commit()

    async def _update_connection_status(self, db: aiosqlite.Connection, sensor_id: str, status: str):
        """Update connection status"""
        await db.execute(
            "UPDATE sensors SET connection_status = ? WHERE sensor_id = ?",
            (status, sensor_id)
        )
        await db.commit()

    async def _generate_sensor_id(self, db: aiosqlite.Connection, adc_address: str) -> str:
        """Generate next sensor ID: PH-001, PH-002, ..."""
        cursor = await db.execute(
            "SELECT sensor_id FROM sensors WHERE sensor_id LIKE 'PH-%' ORDER BY id DESC LIMIT 1"
        )
        last = await cursor.fetchone()

        if not last:
            return "PH-001"

        last_num = int(last["sensor_id"].split("-")[1])
        return f"PH-{str(last_num + 1).zfill(3)}"

    async def _create_sensor(
            self,
            db: aiosqlite.Connection,
            sensor_id: str,
            detected: DetectedSensor
    ) -> Dict:
        """Create new sensor in database"""
        cursor = await db.execute("""
            INSERT INTO sensors (
                sensor_id, sensor_type, friendly_name,
                hardware_port, adc_address, adc_channel,
                connection_status, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (
            sensor_id,
            "ph",
            None,  # User can set friendly name later
            detected.hardware_port,
            detected.adc_address,
            detected.adc_channel,
            "connected"
        ))

        await db.commit()

        logger.info(f"✅ Created new sensor: {sensor_id} at {detected.hardware_port}")

        return {
            "id": cursor.lastrowid,
            "sensor_id": sensor_id,
            "sensor_type": "ph",
            "friendly_name": None,
            "hardware_port": detected.hardware_port,
            "adc_address": detected.adc_address,
            "adc_channel": detected.adc_channel,
            "connection_status": "connected",
            "is_active": True
        }

    async def update_friendly_name(
            self,
            db: aiosqlite.Connection,
            sensor_id: str,
            friendly_name: str
    ):
        """Update sensor friendly name"""
        await db.execute(
            "UPDATE sensors SET friendly_name = ? WHERE sensor_id = ?",
            (friendly_name, sensor_id)
        )
        await db.commit()
        logger.info(f"Updated sensor {sensor_id} name to: {friendly_name}")

    async def remap_sensor(
            self,
            db: aiosqlite.Connection,
            sensor_id: str,
            new_port: str,
            reason: str = "manual_remap",
            user_id: Optional[int] = None
    ):
        """Remap sensor to new hardware port"""
        # Get old port
        cursor = await db.execute(
            "SELECT hardware_port FROM sensors WHERE sensor_id = ?",
            (sensor_id,)
        )
        row = await cursor.fetchone()
        old_port = row["hardware_port"] if row else None

        # Update sensor
        await db.execute(
            "UPDATE sensors SET hardware_port = ? WHERE sensor_id = ?",
            (new_port, sensor_id)
        )

        # Log mapping history
        await db.execute("""
            INSERT INTO sensor_mapping_history (sensor_id, old_port, new_port, mapped_by, reason)
            VALUES (?, ?, ?, ?, ?)
        """, (sensor_id, old_port, new_port, user_id, reason))

        await db.commit()
        logger.info(f"Remapped sensor {sensor_id}: {old_port} → {new_port}")

    async def get_all_sensors(self, db: aiosqlite.Connection) -> List[Dict]:
        """Get all registered sensors (only PH-001 to PH-004)"""
        cursor = await db.execute("""
            SELECT s.*,
                   c.slope_average as last_slope,
                   c.timestamp as last_calibration_date
            FROM sensors s
            LEFT JOIN calibrations c ON s.last_calibration_id = c.id
            WHERE s.is_active = TRUE
              AND s.sensor_id IN ('PH-001', 'PH-002', 'PH-003', 'PH-004')
            ORDER BY s.sensor_id
        """)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    def generate_calibration_fingerprint(self, coefficients: List[float]) -> str:
        """Generate unique fingerprint from calibration coefficients"""
        coeff_str = ",".join([f"{c:.6f}" for c in coefficients])
        return hashlib.md5(coeff_str.encode()).hexdigest()[:16]