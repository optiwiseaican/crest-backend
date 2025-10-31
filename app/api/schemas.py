from pydantic import BaseModel
from typing import List, Optional

class CalibrationStartRequest(BaseModel):
    mode: str = "5_point"  # Only "5_point" is supported

class CalibrationCaptureRequest(BaseModel):
    buffer_index: int
    buffer_ph: float

class CalibrationCaptureResponse(BaseModel):
    success: bool
    buffer_index: int
    buffer_ph: float
    captured_voltage: float
    message: str

class CalibrationFinalizeResponse(BaseModel):
    success: bool
    coefficients: List[float]
    slopes: Optional[List[float]] = None
    slope_average: float
    message: str