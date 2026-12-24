"""Sensor loop: reads every configured pH sensor and the thermometer, converts to pH,
keeps the live readings in memory and raises/resolves alerts.

All hardware access happens in a worker thread (one call per tick), so the event
loop - and with it the API and the WebSocket - never waits on I2C/SPI.
"""
import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Tuple

import aiosqlite

from .config import settings
from .domain.calibration_engine import Calibration
from .domain.max31865_reader import get_max31865
from .domain.real_adc import (
    SAMPLES_PER_READ, default_wiring, format_adc_address, get_real_adc,
    hardware_port_name, parse_adc_address,
)
from .infrastructure.database import db_instance
from .infrastructure.json_store import JsonStore
from .infrastructure.ws_manager import WSManager
from .services.alert_service import AlertService
from .services import calibration_compliance
from .services.calibration_service import CalibrationService, STABILITY_THRESHOLD_MV

logger = logging.getLogger(__name__)

FALLBACK_TEMPERATURE_C = 25.0
# Electrode signal limits (single-ended, gain 1): below MIN the input is floating/shorted.
MIN_VALID_MV = 0.5
MAX_VALID_MV = 4100.0
FAILURES_BEFORE_OFFLINE = 3
STABILITY_WINDOW = 10           # readings (~2 s) considered for the "stable" flag
CACHE_REFRESH_SECONDS = 5.0     # sensors / calibrations are re-read from the DB this often


@dataclass
class _SensorRuntime:
    """Connection tracking for one sensor (kept between ticks)."""
    connected: bool = False
    consecutive_failures: int = 0
    recent_mv: Deque[float] = field(default_factory=lambda: deque(maxlen=STABILITY_WINDOW))
    last_error: Optional[str] = None
    db_status: Optional[str] = None

    def update(self, voltage_mv: Optional[float], sample_count: int) -> bool:
        ok = (voltage_mv is not None and sample_count >= 1
              and MIN_VALID_MV <= voltage_mv <= MAX_VALID_MV)
        if ok:
            self.consecutive_failures = 0
            self.connected = True
            self.recent_mv.append(voltage_mv)
        else:
            self.consecutive_failures += 1
            if self.consecutive_failures >= FAILURES_BEFORE_OFFLINE:
                self.connected = False
                self.recent_mv.clear()
        return self.connected

    def stability(self) -> Tuple[bool, Optional[float]]:
        """(is_stable, spread in mV over the recent window)."""
        if len(self.recent_mv) < self.recent_mv.maxlen:
            return False, None
        spread = max(self.recent_mv) - min(self.recent_mv)
        return spread <= STABILITY_THRESHOLD_MV, spread


class _BgHandle:
    def __init__(self, task: asyncio.Task, store: JsonStore):
        self.task = task
        self.store = store


_runtime: Dict[str, _SensorRuntime] = {}
_caches_stale = True
_temperature_source: Optional[str] = None


def invalidate_caches() -> None:
    """Call after changing sensors or calibrations so the loop picks it up on the next tick."""
    global _caches_stale
    _caches_stale = True


def _read_hardware(wiring: Dict[str, Tuple[int, int]]) -> dict:
    """Blocking: one pass over the thermometer and every sensor input. Runs in a thread."""
    adc = get_real_adc()
    result = {"adc_available": adc.is_available(), "sensors": {}, "temperature": None, "temp_source": None}

    try:
        celsius = get_max31865(rtd_type="PT100", wires=2).read_temperature()
        if celsius is not None and 0.0 < celsius < 100.0:
            result["temperature"], result["temp_source"] = celsius, "max31865"
    except Exception as e:
        logger.debug("MAX31865 read failed: %s", e)

    if not result["adc_available"]:
        return result

    if result["temperature"] is None:
        try:
            celsius = adc.read_lm35_celsius(reserved_inputs=wiring.values())
            if celsius is not None:
                result["temperature"], result["temp_source"] = celsius, "lm35"
        except Exception as e:
            logger.debug("LM35 read failed: %s", e)

    for sensor_id, (address, channel) in wiring.items():
        try:
            result["sensors"][sensor_id] = adc.read_filtered_mv(address, channel, SAMPLES_PER_READ)
        except Exception as e:
            result["sensors"][sensor_id] = e
    return result


async def _load_sensors(db: aiosqlite.Connection) -> List[dict]:
    placeholders = ",".join("?" * len(settings.SENSOR_IDS))
    cursor = await db.execute(f"""
        SELECT sensor_id, friendly_name, hardware_port, adc_address, adc_channel, connection_status
        FROM sensors
        WHERE is_active = 1 AND sensor_id IN ({placeholders})
        ORDER BY sensor_id
    """, list(settings.SENSOR_IDS))
    return [dict(row) for row in await cursor.fetchall()]


async def _load_calibrations(db: aiosqlite.Connection, sensor_ids: List[str]) -> Dict[str, dict]:
    """Newest completed calibration per sensor (one query, one row each)."""
    if not sensor_ids:
        return {}
    placeholders = ",".join("?" * len(sensor_ids))
    cursor = await db.execute(f"""
        SELECT c.sensor_id, c.phCalCoeff, c.temperature, c.timestamp, c.slope_average
        FROM calibrations c
        JOIN (SELECT c.sensor_id, MAX(c.id) AS id FROM calibrations c
              WHERE c.status = 'completed' AND c.sensor_id IN ({placeholders})
                AND {calibration_compliance.IN_USE_FILTER}
              GROUP BY c.sensor_id) latest ON latest.id = c.id
    """, sensor_ids)
    calibrations: Dict[str, dict] = {}
    for row in await cursor.fetchall():
        calibration = Calibration.from_stored(row["phCalCoeff"], temperature_c=None)
        if calibration is None:
            continue
        calibrations[row["sensor_id"]] = {
            "calibration": calibration,
            "flat": calibration.to_flat(),
            "timestamp": row["timestamp"],
            "slope_average": row["slope_average"],
        }
    return calibrations


async def _record_connection_change(db: aiosqlite.Connection, sensor_id: str,
                                    runtime: _SensorRuntime, connected: bool) -> None:
    status = "connected" if connected else "offline"
    if runtime.db_status == status:
        return
    runtime.db_status = status
    try:
        await db.execute("""
            UPDATE sensors
            SET connection_status = ?,
                last_seen_at = CASE WHEN ? = 'connected'
                                    THEN STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')
                                    ELSE last_seen_at END
            WHERE sensor_id = ?
        """, (status, status, sensor_id))
        await db.commit()
    except Exception as e:
        logger.warning("Could not store connection status for %s: %s", sensor_id, e)


async def _check_alerts(alerts: AlertService, ws_manager: WSManager, sensor_type: str,
                        value: float, temperature: Optional[float], sensor_id: Optional[str]) -> None:
    try:
        created_id = await alerts.check_thresholds(sensor_type, value, temperature, sensor_id=sensor_id)
        if created_id:
            alert = await alerts.get_alert_by_id(created_id)
            if alert:
                await ws_manager.broadcast_alert(alert, "alert_created")
        for alert_id in await alerts.auto_resolve_alerts(sensor_type, value, sensor_id=sensor_id):
            alert = await alerts.get_alert_by_id(alert_id)
            if alert:
                await ws_manager.broadcast_alert(alert, "alert_resolved")
    except Exception as e:
        logger.error("Error checking %s alerts (sensor %s): %s", sensor_type, sensor_id, e)


async def _tick_once(store: JsonStore, service: CalibrationService, db: aiosqlite.Connection,
                     ws_manager: WSManager, cache: dict) -> None:
    global _caches_stale, _temperature_source

    now = time.monotonic()
    if _caches_stale or now - cache.get("loaded_at", 0.0) > CACHE_REFRESH_SECONDS:
        _caches_stale = False
        cache["sensors"] = await _load_sensors(db)
        sensor_ids = [s["sensor_id"] for s in cache["sensors"]]
        cache["calibrations"] = await _load_calibrations(db, sensor_ids)
        cache["calibration_status"] = await calibration_compliance.sensor_statuses(db, sensor_ids)
        cache["loaded_at"] = now
        store.retain_sensors(s["sensor_id"] for s in cache["sensors"])

    sensors: List[dict] = cache["sensors"]
    wiring: Dict[str, Tuple[int, int]] = {}
    for sensor in sensors:
        address = parse_adc_address(sensor["adc_address"])
        channel = sensor["adc_channel"]
        if address is not None and channel in (0, 1, 2, 3):
            wiring[sensor["sensor_id"]] = (address, channel)

    hardware = await asyncio.to_thread(_read_hardware, wiring)

    temperature = hardware["temperature"]
    temp_is_fallback = temperature is None
    if hardware["temp_source"] != _temperature_source:
        _temperature_source = hardware["temp_source"]
        if temp_is_fallback:
            logger.warning("No temperature sensor is responding; showing %.1f °C as a placeholder",
                           FALLBACK_TEMPERATURE_C)
        else:
            logger.info("Temperature source: %s", _temperature_source)
    if temp_is_fallback:
        temperature = FALLBACK_TEMPERATURE_C
    temp_text = f"{temperature:.1f}"

    active_sensor_id = service.active_sensor_id()
    alerts = AlertService(db)

    for sensor in sensors:
        sensor_id = sensor["sensor_id"]
        runtime = _runtime.setdefault(sensor_id, _SensorRuntime(db_status=sensor.get("connection_status")))
        cal = cache["calibrations"].get(sensor_id)
        due = cache.get("calibration_status", {}).get(sensor_id) or {}
        calibration_active = active_sensor_id == sensor_id
        base = {
            "friendly_name": sensor.get("friendly_name"),
            "hardware_port": sensor.get("hardware_port"),
            "temp": temp_text,
            "temp_is_fallback": temp_is_fallback,
            "is_calibrated": cal is not None,
            "phCalCoeff": cal["flat"] if cal else [],
            "last_calibration_timestamp": cal["timestamp"] if cal else None,
            "slope_average": cal["slope_average"] if cal else None,
            "calibration_status": due.get("status"),
            "calibration_status_label": due.get("label"),
            "calibration_due_at": due.get("due_at"),
            "calibration_days_until_due": due.get("days_until_due"),
            "calibration_block_reason": due.get("block_reason"),
            "probe_id": due.get("probe_id"),
            "probe_status": due.get("probe_status"),
            "probe_block_reason": due.get("probe_block_reason"),
            "probe_overridable": bool(due.get("probe_overridable")),
            "calibration_active": calibration_active,
            "calibration_step": None,
            "expected_buffer_ph": None,
            "ph_out_of_range": False,
            "temp_compensated": False,
        }

        def offline(data_source: str) -> dict:
            return {**base, "pH": "0.00", "voltage_mv": 0.0, "status": "OFFLINE",
                    "connection_status": "offline", "data_source": data_source,
                    "is_stable": False, "stability_mv": None,
                    "sensors_connected": {"ph": False, "ec": False, "do": False}}

        try:
            reading = hardware["sensors"].get(sensor_id)
            if isinstance(reading, Exception):
                raise reading
            if not hardware["adc_available"] or sensor_id not in wiring:
                error = ("ADC not available" if not hardware["adc_available"]
                         else f"invalid wiring {sensor.get('adc_address')}/{sensor.get('adc_channel')}")
                if runtime.last_error != error:
                    logger.error("Sensor %s: %s", sensor_id, error)
                    runtime.last_error = error
                runtime.update(None, 0)
                await store.update_sensor_data(sensor_id, offline("adc_error"))
                await _record_connection_change(db, sensor_id, runtime, False)
                continue

            voltage_mv, samples = reading if reading else (None, [])
            connected = runtime.update(voltage_mv, len(samples))
            await _record_connection_change(db, sensor_id, runtime, connected)
            if not connected or voltage_mv is None:
                if runtime.last_error != "disconnected" and not connected:
                    logger.warning("Sensor %s is not responding (%s)", sensor_id,
                                   hardware_port_name(*wiring[sensor_id]))
                    runtime.last_error = "disconnected"
                if not connected:
                    await store.update_sensor_data(sensor_id, offline("sensor_disconnected"))
                continue  # a single bad sample while connected: keep the previous reading

            if runtime.last_error is not None:
                logger.info("Sensor %s is reading normally again", sensor_id)
                runtime.last_error = None

            is_stable, spread = runtime.stability()
            live = {**base, "voltage_mv": round(voltage_mv, 2), "connection_status": "connected",
                    "data_source": "real_sensor", "is_stable": is_stable,
                    "stability_mv": round(spread, 2) if spread is not None else None,
                    "sensors_connected": {"ph": True, "ec": False, "do": False}}

            if calibration_active:
                buffers = store.get("bufferValue", [])
                total = len(buffers)
                index = store.get("current_buffer_index", 0)
                live.update({
                    "pH": "CAL", "status": "CALIBRATING",
                    "calibration_step": f"{min(index + 1, total)}/{total}" if total else None,
                    "expected_buffer_ph": buffers[index] if index < total else None,
                })
            elif cal is None:
                live.update({"pH": "NOT_CAL", "status": "NOT_CALIBRATED"})
            else:
                converted = service.engine.voltage_to_ph(
                    voltage_mv, cal["calibration"],
                    temperature_c=None if temp_is_fallback else temperature)
                live["temp_compensated"] = converted.temperature_compensated
                live["ph_out_of_range"] = converted.out_of_range
                if converted.ph is None:
                    live.update({"pH": "ERR", "status": "OUT_OF_RANGE"})
                else:
                    live.update({"pH": f"{converted.ph:.2f}", "status": "RUN"})
                    if not converted.out_of_range:
                        await _check_alerts(alerts, ws_manager, "ph", converted.ph,
                                            None if temp_is_fallback else temperature, sensor_id)
            await store.update_sensor_data(sensor_id, live)

        except Exception as e:
            message = f"Error reading sensor {sensor_id}: {e}"
            if runtime.last_error != message:
                logger.error(message)
                runtime.last_error = message
            await store.update_sensor_data(sensor_id, offline("error"))

    # A made-up temperature must never raise or clear a temperature alert.
    if not temp_is_fallback:
        await _check_alerts(alerts, ws_manager, "temperature", temperature, temperature, None)


async def _tick(store: JsonStore, service: CalibrationService, db: aiosqlite.Connection,
                ws_manager: WSManager) -> None:
    cache: dict = {}
    while True:
        try:
            await _tick_once(store, service, db, ws_manager, cache)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Error in background tick: %s", e, exc_info=True)
        await asyncio.sleep(settings.TICK_INTERVAL_SEC)


async def start_background_task(store: JsonStore, service: CalibrationService,
                                ws_manager: WSManager) -> _BgHandle:
    """Start the sensor loop with its own database connection."""
    db = await db_instance.get_connection()
    await ensure_sensors_exist(db)
    invalidate_caches()

    async def _run():
        try:
            await _tick(store, service, db, ws_manager)
        finally:
            await db_instance.return_connection(db)

    return _BgHandle(asyncio.create_task(_run()), store)


async def stop_background_task(handle: _BgHandle) -> None:
    handle.task.cancel()
    try:
        await handle.task
    except asyncio.CancelledError:
        pass
    # Make sure configuration changes still waiting for the debounced write reach the disk.
    await handle.store.flush()


async def ensure_sensors_exist(db: aiosqlite.Connection) -> None:
    """Make the `sensors` table match settings.SENSOR_IDS: create missing rows with the
    default wiring, repair rows whose ADC address/channel is impossible, and deactivate
    pH sensors that are no longer configured."""
    try:
        wiring = default_wiring()
        cursor = await db.execute(
            "SELECT sensor_id, adc_address, adc_channel, is_active FROM sensors WHERE sensor_type = 'ph'")
        existing = {row["sensor_id"]: row for row in await cursor.fetchall()}

        for index, sensor_id in enumerate(settings.SENSOR_IDS, start=1):
            address, channel = wiring[sensor_id]
            port = hardware_port_name(address, channel)
            row = existing.get(sensor_id)
            if row is None:
                await db.execute("""
                    INSERT INTO sensors (sensor_id, sensor_type, friendly_name, device_id,
                                         hardware_port, adc_address, adc_channel,
                                         connection_status, is_active)
                    VALUES (?, 'ph', NULL, ?, ?, ?, ?, 'offline', 1)
                """, (sensor_id, f"EPT{2000 + index}", port, format_adc_address(address), channel))
                logger.info("Created sensor %s on %s", sensor_id, port)
                continue
            valid = parse_adc_address(row["adc_address"]) is not None and row["adc_channel"] in (0, 1, 2, 3)
            if not valid:
                await db.execute("""
                    UPDATE sensors SET hardware_port = ?, adc_address = ?, adc_channel = ?
                    WHERE sensor_id = ?
                """, (port, format_adc_address(address), channel, sensor_id))
                logger.warning("Sensor %s had invalid wiring (%s, channel %s); reset to %s",
                               sensor_id, row["adc_address"], row["adc_channel"], port)
            if not row["is_active"]:
                await db.execute("UPDATE sensors SET is_active = 1 WHERE sensor_id = ?", (sensor_id,))

        for sensor_id, row in existing.items():
            if sensor_id not in settings.SENSOR_IDS and row["is_active"]:
                await db.execute(
                    "UPDATE sensors SET is_active = 0, connection_status = 'offline' WHERE sensor_id = ?",
                    (sensor_id,))
                logger.info("Deactivated sensor %s (not in SENSOR_IDS)", sensor_id)

        await db.commit()
    except Exception as e:
        await db.rollback()
        logger.error("Error preparing the sensors table: %s", e, exc_info=True)
