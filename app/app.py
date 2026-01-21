from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, Depends, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from typing import Optional
import aiosqlite
from pathlib import Path

from .config import settings
from .logging_config import configure_logging
from .infrastructure.json_store import JsonStore
from .infrastructure.database import db_instance, get_db
from .infrastructure.ws_manager import WSManager
from .services.calibration_service import CalibrationService
from .services.auth_service import AuthService
from .domain.calibration_engine import CalibrationEngine
from .background import start_background_task, stop_background_task

# Import routers
from .api.routes import status as status_router, alert_routes
from .api.routes import calibration as calibration_router
from .api.routes import ws as ws_router
from .api.routes import auth_routes
from .api.routes import audit_routes
from .api.routes import calibration_history_routes_db
from .api.routes import log_routes
from .api.routes import device_routes
from .api.routes import sensor_routes  # NEW: Multi-sensor routes
from .api.routes import role_routes  # NEW: Role management routes
from .hardware.thermal_printer import get_printer


async def get_current_user(
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db)
):
    """Dependency to get current authenticated user"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )

    token = authorization.replace("Bearer ", "")
    user = await AuthService.get_current_user(db, token)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token"
        )

    return user


def create_app() -> FastAPI:
    configure_logging()

    store_path = Path(settings.DATA_STORE_PATH).resolve()
    store = JsonStore(store_path)

    ws_manager = WSManager()

    engine = CalibrationEngine()
    service = CalibrationService(store=store, engine=engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Application lifespan - startup and shutdown"""
        print("🚀 Starting CREST Backend API...")

        await db_instance.init_database()

        # ✅ Initialize thermal printer
        printer = get_printer()
        if printer.is_available():
            print("✅ Thermal printer initialized")
            # printer.print_test_receipt()
        else:
            print("⚠️ Thermal printer not found (logs will still save)")

        bg = await start_background_task(store=store, service=service, ws_manager=ws_manager)
        print("✅ Background task started (multi-sensor mode)")

        yield

        print("🛑 Shutting down CREST Backend API...")
        await stop_background_task(bg)
        printer.close()
        print("✅ Background task stopped")

    app = FastAPI(
        title="CREST pH Backend – Multi-Sensor Calibration System",
        description="Backend API for CREST pH sensor with multi-sensor support, authentication and audit trail",
        version="3.0.0",  # Version bump for multi-sensor
        lifespan=lifespan
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Register routers
    app.include_router(auth_routes.get_router(), tags=["authentication"])
    app.include_router(status_router.get_router(store), tags=["status"])

    app.include_router(
        device_routes.get_router(store, get_current_user_dependency=get_current_user),
        tags=["devices"]
    )

    # NEW: Multi-sensor routes
    app.include_router(
        sensor_routes.get_router(get_current_user_dependency=get_current_user),
        tags=["sensors"]
    )

    app.include_router(
        calibration_router.get_router(service, get_current_user_dependency=get_current_user),
        tags=["calibration"]
    )

    app.include_router(ws_router.get_router(store), tags=["websocket"])

    app.include_router(
        audit_routes.get_router(get_current_user_dependency=get_current_user),
        prefix="/api",
        tags=["audit"]
    )

    app.include_router(
        calibration_history_routes_db.get_router(get_current_user_dependency=get_current_user),
        tags=["calibration_history"]
    )

    app.include_router(
        log_routes.get_router(get_current_user),
        tags=["logs"]
    )

    app.include_router(
        alert_routes.get_router(get_current_user_dependency=get_current_user),
        tags=["alerts"]
    )

    # NEW: Role management routes
    app.include_router(
        role_routes.router,
        tags=["roles"]
    )

    @app.get("/")
    async def root():
        return {
            "message": "CREST Backend API v3.0 - Multi-Sensor Edition",
            "features": [
                "Multi-Sensor pH Monitoring (3-5 sensors)",
                "Auto-Detection & Sensor Registry",
                "Per-Sensor Calibration",
                "Separate Data Logs per Sensor",
                "User Authentication (Super Admin, Admin, Operator)",
                "Audit Trail",
                "Calibration History",
                "WebSocket Real-time Data",
                "Role-based Access Control",
                "Thermal Printer Support"
            ],
            "endpoints": {
                "auth": "/api/auth/*",
                "sensors": "/api/sensors/*",  # NEW
                "calibration": "/api/calibration/*",
                "audit": "/api/audit/*",
                "logs": "/api/logs/*",
                "status": "/api/status",
                "docs": "/docs"
            },
            "new_in_v3": [
                "Multiple pH sensors support (PH-001, PH-002, ...)",
                "Hardware auto-detection",
                "Per-sensor calibration coefficients",
                "Sensor-specific data filtering",
                "Sensor remapping capabilities"
            ]
        }

    return app