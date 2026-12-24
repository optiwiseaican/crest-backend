import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.routes import (
    alert_routes,
    audit_routes,
    auth_routes,
    calibration as calibration_router,
    calibration_history_routes_db,
    device_routes,
    file_routes,
    log_routes,
    role_routes,
    sensor_routes,
    probe_routes,
    recovery_routes,
    signature_routes,
    system_routes,
    status as status_router,
    ws as ws_router,
)
from .background import start_background_task, stop_background_task
from .config import settings
from .deps import get_current_user
from .domain.calibration_engine import CalibrationEngine
from .hardware.thermal_printer import get_printer
from .infrastructure.database import db_instance, resolve_path
from .infrastructure.json_store import JsonStore
from .infrastructure.ws_manager import WSManager
from .logging_config import configure_logging
from .services import signable_records  # noqa: F401  (registers what can be signed)
from .services import health_service
from .services.audit_service import AuditService
from .services.calibration_service import CalibrationService

logger = logging.getLogger(__name__)

API_VERSION = "3.1.0"
SESSION_PURGE_INTERVAL_SEC = 3600


async def _purge_sessions_forever():
    while True:
        await asyncio.sleep(SESSION_PURGE_INTERVAL_SEC)
        try:
            await db_instance.purge_expired_sessions()
        except Exception:
            logger.exception("Could not purge expired sessions")


async def _record_startup() -> None:
    """Check the audit trail's hash chain and record that the system started."""
    db = await db_instance.get_connection()
    try:
        check = await AuditService.verify_integrity(db)
        if check.valid:
            logger.info("Audit trail verified: %d records", check.verified_records)
        else:
            logger.critical(
                "AUDIT TRAIL INTEGRITY FAILURE at record %s: %s",
                check.failed_record_id, check.reason)
            await AuditService.log_action(
                db=db, action="audit_integrity_failed", entity_type="audit", module="AUDIT_TRAIL",
                entity_id=str(check.failed_record_id), error_message=check.reason,
                new_value=f"verified_records={check.verified_records}; trigger=startup",
                status="failed", best_effort=True)
        await AuditService.log_action(
            db=db, action="system_startup", entity_type="system",
            new_value=f"version={API_VERSION}; audit_records={check.verified_records}; "
                      f"audit_integrity={'OK' if check.valid else 'FAILED'}",
            best_effort=True)
    finally:
        await db_instance.return_connection(db)


def create_app() -> FastAPI:
    configure_logging()

    store = JsonStore(resolve_path(settings.DATA_STORE_PATH))
    ws_manager = WSManager()
    service = CalibrationService(store=store, engine=CalibrationEngine())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Starting CREST backend %s", API_VERSION)
        await db_instance.init_database()
        await _record_startup()

        printer = get_printer()
        if printer.is_available():
            logger.info("Thermal printer ready")
        else:
            logger.warning("Thermal printer not found (logs are still saved)")

        background = await start_background_task(store=store, service=service, ws_manager=ws_manager)
        purge_task = asyncio.create_task(_purge_sessions_forever())
        housekeeping = [
            asyncio.create_task(system_routes.scheduled_backups_forever()),
            asyncio.create_task(health_service.monitor_forever(
                db_instance.get_connection, db_instance.return_connection, store)),
        ]
        logger.info("Sensor loop started for %s", ", ".join(settings.SENSOR_IDS))

        try:
            yield
        finally:
            logger.info("Shutting down CREST backend")
            for task in (purge_task, *housekeeping):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await stop_background_task(background)
            with suppress(Exception):
                printer.close()
            await db_instance.close_pool()

    docs = settings.ENABLE_DOCS
    app = FastAPI(
        title="CREST pH Backend",
        description="Multi-sensor pH monitoring, calibration, logging, alerts and audit trail",
        version=API_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.store = store
    app.state.ws_manager = ws_manager

    # The desktop UI is not a browser and needs no CORS. Browser origins must be listed
    # explicitly in CORS_ORIGINS; "*" is never combined with credentials.
    origins = [origin for origin in settings.CORS_ORIGINS if origin and origin != "*"]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )
    if "*" in settings.CORS_ORIGINS:
        logger.warning("CORS_ORIGINS contains '*', which is ignored. List the allowed origins instead.")

    # NOTE: the status router must stay ahead of the sensor router so that
    # /api/sensors/status is not captured by /api/sensors/{sensor_id}.
    app.include_router(auth_routes.get_router())
    app.include_router(recovery_routes.get_router())
    app.include_router(status_router.get_router(store), tags=["status"])
    app.include_router(device_routes.get_router(store, get_current_user_dependency=get_current_user))
    app.include_router(sensor_routes.get_router(get_current_user_dependency=get_current_user))
    app.include_router(
        calibration_router.get_router(service, get_current_user_dependency=get_current_user))
    app.include_router(ws_router.get_router(store, ws_manager), tags=["websocket"])
    app.include_router(audit_routes.get_router(), prefix="/api")
    app.include_router(
        calibration_history_routes_db.get_router(get_current_user_dependency=get_current_user))
    app.include_router(log_routes.get_router(get_current_user))
    app.include_router(alert_routes.get_router(get_current_user_dependency=get_current_user))
    app.include_router(role_routes.router)
    app.include_router(signature_routes.get_router())
    app.include_router(probe_routes.get_router(service))
    app.include_router(file_routes.get_router())
    app.include_router(system_routes.get_router())

    @app.get("/")
    async def root():
        return {"name": "CREST Backend API", "version": API_VERSION}

    return app
