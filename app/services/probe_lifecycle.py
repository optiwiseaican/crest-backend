"""Rules for probe expiry, use and slope degradation. Pure: no database, and the caller
supplies today's date.

* A probe expires on the earlier of its manufacturer expiry date and the end of its
  operational life (activation date + months). The expiry date is the last usable day.
* Only an Active probe that has not expired may be used. An expired probe that was in
  service can be used after an audited override; every other block is final.
"""
import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

REGISTERED, ACTIVE, RESTRICTED, INACTIVE, RETIRED = (
    "Registered", "Active", "Restricted", "Inactive", "Retired")
# Conditions shown to people on top of the stored statuses.
EXPIRING_SOON, EXPIRED = "Expiring soon", "Expired"
EXPIRING_SOON_DAYS = 30


# ---------------------------------------------------------------------------
# Dates and expiry
# ---------------------------------------------------------------------------
def parse_day(text: Any) -> Optional[date]:
    """A `yyyy-MM-dd` date, or None for blank or malformed text."""
    value = str(text or "").strip()
    if len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def plus_months(day: date, months: int) -> date:
    """The same day `months` later; pulled back when that month is shorter."""
    index = day.year * 12 + day.month - 1 + months
    year, month = index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class Expiry:
    manufacturer: Optional[date]
    operational: Optional[date]
    effective: Optional[date]
    days_remaining: Optional[int]       # negative once expired; None without an expiry

    @property
    def expired(self) -> bool:
        return self.days_remaining is not None and self.days_remaining < 0

    def as_dict(self) -> Dict[str, Any]:
        text = lambda day: day.isoformat() if day else None  # noqa: E731
        return {"manufacturer_expiry_date": text(self.manufacturer),
                "operational_expiry_date": text(self.operational),
                "expiry_date": text(self.effective), "days_remaining": self.days_remaining}


def expiry(probe: Mapping[str, Any], today: date) -> Expiry:
    manufacturer = parse_day(probe.get("manufacturer_expiry_date"))
    activated = parse_day(probe.get("activation_date"))
    months = int(probe.get("operational_life_months") or 0)
    # Activated on 1 January with a 12-month life: usable up to and including 31 December.
    operational = plus_months(activated, months) - timedelta(days=1) if activated and months > 0 else None
    effective = min((d for d in (manufacturer, operational) if d), default=None)
    return Expiry(manufacturer, operational, effective,
                  (effective - today).days if effective else None)


def condition(probe: Mapping[str, Any], today: date) -> str:
    """The status a person should see once expiry is taken into account."""
    status = probe["status"]
    if status in (RETIRED, RESTRICTED, INACTIVE):
        return status
    ends = expiry(probe, today)
    if ends.expired:
        return EXPIRED
    if status == REGISTERED:
        return REGISTERED
    if ends.days_remaining is not None and ends.days_remaining <= EXPIRING_SOON_DAYS:
        return EXPIRING_SOON
    return ACTIVE


@dataclass(frozen=True)
class UseDecision:
    allowed: bool
    overridable: bool = False
    message: str = ""


def use_decision(probe: Mapping[str, Any], today: date) -> UseDecision:
    """Whether the probe may be used for a calibration or a measurement today."""
    name, state = probe["probe_id"], condition(probe, today)
    if state in (ACTIVE, EXPIRING_SOON):
        return UseDecision(True)
    if state == EXPIRED:
        # Only a probe that was in service can be overridden; one never activated cannot.
        return UseDecision(False, probe["status"] == ACTIVE,
                           f"Probe {name} expired on {expiry(probe, today).effective} and cannot be used.")
    if state == RESTRICTED:
        why = str(probe.get("lifecycle_reason") or "").strip()
        return UseDecision(False, False, f"Probe {name} is Restricted and cannot be used."
                           + (f" Reason: {why}" if why else ""))
    if state == INACTIVE:
        return UseDecision(False, False, f"Probe {name} is Inactive. Activate it before use.")
    if state == REGISTERED:
        return UseDecision(False, False,
                           f"Probe {name} is Registered but not activated. Activate it before use.")
    return UseDecision(False, False, f"Probe {name} is Retired and cannot be used.")


# ---------------------------------------------------------------------------
# Slope degradation
# ---------------------------------------------------------------------------
NO_DATA, GOOD, MONITOR, WARNING, ACTION_REQUIRED, INVESTIGATION_REQUIRED = (
    "NO_DATA", "GOOD", "MONITOR", "WARNING", "ACTION_REQUIRED", "INVESTIGATION_REQUIRED")
TREND_LABELS = {
    NO_DATA: "No data", GOOD: "Good", MONITOR: "Monitor", WARNING: "Warning",
    ACTION_REQUIRED: "Action required", INVESTIGATION_REQUIRED: "Investigation required",
}
MONITOR_DEGRADATION_PCT = 3.0       # fall from the baseline, in percent of the baseline
WARNING_DEGRADATION_PCT = 5.0
REPEATED_FAILURES = 2
CONSECUTIVE_DECLINES = 2


@dataclass(frozen=True)
class TrendPoint:
    slope_pct: Optional[float]
    accepted: bool
    method: str     # slopes are compared only between calibrations with the same method


def _pct(value: Optional[float]) -> str:
    return "--" if value is None else f"{value:.1f}%"


def slope_trend(history: Sequence[TrendPoint], slope_min: Optional[float] = None,
                slope_max: Optional[float] = None) -> Dict[str, Any]:
    """Slope degradation across a probe's calibrations, given oldest first.

    The baseline is the first accepted calibration made with the same method as the latest
    accepted one. The result recommends a review; it never declares the probe defective.
    """
    failures = 0
    for point in reversed(history):
        if point.accepted:
            break
        failures += 1
    usable = [p for p in history if p.accepted and p.slope_pct is not None]
    slopes: List[float] = [p.slope_pct for p in usable if p.method == usable[-1].method]
    baseline = slopes[0] if slopes else None
    latest = slopes[-1] if slopes else None
    previous = slopes[-2] if len(slopes) > 1 else None
    degradation = (baseline - latest) / baseline * 100.0 if baseline else None
    declines = 0
    for index in range(len(slopes) - 1, 0, -1):
        if slopes[index] >= slopes[index - 1]:
            break
        declines += 1

    if failures >= REPEATED_FAILURES:
        status, summary = INVESTIGATION_REQUIRED, (
            f"The last {failures} calibrations failed. Inspect the probe before further use.")
    elif latest is None:
        status, summary = NO_DATA, "No accepted calibration with a slope has been recorded yet."
    elif slope_min is not None and latest < slope_min:
        status, summary = ACTION_REQUIRED, (
            f"Latest slope {_pct(latest)} is below the accepted minimum {_pct(slope_min)}.")
    elif slope_max is not None and latest > slope_max:
        status, summary = ACTION_REQUIRED, (
            f"Latest slope {_pct(latest)} is above the accepted maximum {_pct(slope_max)}.")
    elif degradation is not None and degradation >= WARNING_DEGRADATION_PCT:
        status, summary = WARNING, (f"Slope has fallen {_pct(degradation)} from the baseline "
                                    f"{_pct(baseline)}. Schedule an inspection.")
    elif degradation is not None and degradation >= MONITOR_DEGRADATION_PCT:
        status, summary = MONITOR, (f"Slope has fallen {_pct(degradation)} from the baseline "
                                    f"{_pct(baseline)}. Watch the next calibrations.")
    elif declines >= CONSECUTIVE_DECLINES:
        status, summary = MONITOR, (f"Slope has fallen in each of the last {declines} calibrations. "
                                    "Watch the next calibrations.")
    elif len(slopes) == 1:
        status, summary = GOOD, (f"Baseline slope {_pct(latest)} recorded. A trend needs a second "
                                 "accepted calibration.")
    else:
        status, summary = GOOD, f"Slope is stable at {_pct(latest)} against the baseline {_pct(baseline)}."
    return {
        "status": status, "label": TREND_LABELS[status], "summary": summary,
        "baseline_slope": baseline, "latest_slope": latest, "previous_slope": previous,
        "change_from_previous": latest - previous if previous is not None else None,
        "degradation_pct": degradation, "consecutive_declines": declines,
        "consecutive_failures": failures, "compared_calibrations": len(slopes),
    }
