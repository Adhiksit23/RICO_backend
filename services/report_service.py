"""
Service layer for generating Quality and Prescription Reports.
Handles database querying for calibration ranges, part defects, predictions,
and generates multi-sheet Excel (.xlsx) workbooks matching RICO specifications.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone, timedelta, date
import io
import logging
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field
import psycopg2

from services.config import (
    DB_CONFIG,
    PREDICTION_CALIBRATION_ENABLED,
    PREDICTION_CALIBRATION_K,
)

logger = logging.getLogger(__name__)


# ─── Pydantic Schemas for Report Generation ──────────────────────────
class ParameterMinMeanMax(BaseModel):
    min: Union[float, int, str] = "-"
    mean: Union[float, int, str] = "-"
    max: Union[float, int, str] = "-"
    unit: str = ""


class PrescribedParameterRow(BaseModel):
    machine_id: str
    die_id: str
    prescription_id: str
    date_provided: str
    effective_from: str = ""
    effective_to: str = "Current (Active)"
    is_active: bool = True
    parts_linked_count: int = 0
    units: Dict[str, str] = Field(default_factory=dict)
    parameters: Dict[str, ParameterMinMeanMax] = Field(default_factory=dict)


class DefectPredictionMap(BaseModel):
    ok: str = "OK"
    blow_hole: str = "0"
    non_filling: str = "0"
    porosity: str = "0"
    shrinkage: str = "0"
    chip_off: str = "0"
    crack: str = "0"


class DefectRecordedMap(BaseModel):
    ok: str = "OK"
    blow_hole: str = "0"
    non_filling: str = "0"
    porosity: str = "0"
    shrinkage: str = "0"
    chip_off: str = "0"
    crack: str = "0"
    other: str = "0"


class PartDefectComparisonRow(BaseModel):
    source: str = "Neuriot labs"
    today_date: str
    machine_id: str
    die_id: str
    manufactured_date: str
    manufactured_time: str
    part_serial: str
    customer_qr: str
    status: str = ""                   # normalized traceability status from rico.part.status
    inspection_state: str = ""         # CONFIRMED_OK | CONFIRMED_DEFECT | PRELIMINARY_DEFECT_IN_PROGRESS | PENDING_INSPECTION | OVERDUE_INSPECTION | STATUS_MISMATCH | UNKNOWN
    prescription_id: str
    predicted: DefectPredictionMap
    recorded: DefectRecordedMap
    # OOR (out-of-range parameter) data from rico.part_quality
    monitor_verdict: str = ""          # e.g. "PASS" / "FAIL" from monitor_verdict column
    params_out_of_range: int = 0       # number of parameters outside calibrated range
    params_compared: int = 0           # number of parameters actually compared
    params_total: int = 0              # total parameters in the shot
    max_calibrated_prob_pct: float = 0.0
    max_implied_raw_prob_pct: float = 0.0
    parameters: Dict[str, Any] = Field(default_factory=dict) # Core 23 process parameters


class MonthOption(BaseModel):
    value: str
    label: str


class ReportFilterCounts(BaseModel):
    total_parts: int = 0
    recorded_ok: int = 0
    recorded_defect: int = 0
    recorded_defect_in_progress: int = 0
    recorded_in_progress: int = 0
    pending_inspection: int = 0
    overdue_inspection: int = 0
    recorded_unknown: int = 0
    status_mismatch: int = 0
    predicted_ok: int = 0
    predicted_defect: int = 0
    not_scanned: int = 0
    scanned_parts: int = 0
    coverage_pct: float = 0.0


class ReportSummary(BaseModel):
    total_prescriptions: int
    total_parts: int
    die: str
    machine: str
    period: str
    matching_parts: int = 0
    filtered_total: int = 0
    page: int = 1
    page_size: int = 500
    total_pages: int = 1
    preview_truncated: bool = False
    too_large: bool = False
    size_warning: Optional[str] = None
    available_months: List[MonthOption] = Field(default_factory=list)
    filter_counts: ReportFilterCounts = Field(default_factory=ReportFilterCounts)
    parameter_units: Dict[str, str] = Field(default_factory=dict)


class DefectAccuracyItem(BaseModel):
    defect_type: str
    predicted_count: int
    gains: int
    losses: int
    actual_count: int = 0
    missed_count: int = 0
    recall_pct: float = 0.0
    accuracy_pct: float


class AccuracyPartAuditRow(BaseModel):
    part_serial: str
    customer_qr: str
    status: str = ""                   # traceability status from rico.part.status
    inspection_state: str = ""
    prescription_id: str
    machine_id: str
    die_id: str
    manufactured_date: str
    manufactured_time: str
    defect_type: str
    predicted_label: str
    recorded_label: str
    outcome: str  # "GAIN" | "LOSS" | "MISSED"


class PredictionAccuracyReport(BaseModel):
    sample_size: int
    total_gains: int
    total_losses: int
    overall_accuracy_pct: float
    ok_accuracy_pct: float = 100.0
    ng_accuracy_pct: float = 0.0
    balanced_accuracy_pct: float = 50.0
    part_precision_pct: float = 0.0
    f1_score_pct: float = 0.0
    total_parts_evaluated: int = 0
    unscanned_count: int = 0
    pending_inspection_count: int = 0
    true_ok_count: int = 0
    false_ng_count: int = 0
    false_ok_count: int = 0
    true_ng_count: int = 0
    actual_ok_count: int = 0
    actual_ng_count: int = 0
    actual_ng_in_scope_count: int = 0
    actual_ng_other_only_count: int = 0
    true_ng_in_scope_count: int = 0
    ng_in_scope_recall_pct: float = 0.0
    max_calibrated_prob_pct: float = 0.0
    max_implied_raw_prob_pct: float = 0.0
    calibration_k_used: Optional[float] = None
    threshold_pct: float = 60.0
    oor_gate: int = 4
    accuracy_interpretation_note: str = ""
    breakdown: List[DefectAccuracyItem] = Field(default_factory=list)
    audit_rows: List[AccuracyPartAuditRow] = Field(default_factory=list)
    missed_defects: List[AccuracyPartAuditRow] = Field(default_factory=list)


class HourlyMismatchRow(BaseModel):
    date: str
    hour_window: str
    machine_id: str
    die_id: str
    total_shots: int
    mismatched_shots: int
    mismatch_rate_pct: float
    recorded_defects: int
    predicted_defects: int
    top_deviations: str = ""


class HourlyRecipeMismatchRow(BaseModel):
    date: str
    hour_window: str
    machine_id: str
    die_id: str
    total_shots: int
    setpoint_covered_shots: int = 0
    missing_setpoint_shots: int = 0
    mismatched_shots: int
    mismatch_rate_pct: float
    deviated_parameters_count: int
    unavailable_parameters_count: int = 0
    lower_mismatches: List[str] = Field(default_factory=list)
    upper_mismatches: List[str] = Field(default_factory=list)
    deviated_parameters: List[str] = Field(default_factory=list)
    unavailable_parameters: List[str] = Field(default_factory=list)
    status: str = "COMPLIANT"


class ReportPreviewResponse(BaseModel):
    prescribed_parameters: List[PrescribedParameterRow]
    part_defect_records: List[PartDefectComparisonRow]
    prediction_accuracy: PredictionAccuracyReport
    hourly_mismatches: List[HourlyMismatchRow] = Field(default_factory=list)
    hourly_recipe_mismatches: List[HourlyRecipeMismatchRow] = Field(default_factory=list)
    summary: ReportSummary


# Single source of truth for the 23 standard process parameters in exact order
REPORT_PARAMETERS: List[Tuple[str, List[str]]] = [
    ("Acc Position 1", ["accel_point", "ACC_POSITION_1_mm_value", "acc_position_1"]),
    ("Biscuit Thickness", ["biscuit_thickness", "BISCUIT_THICKNESS_mm_value"]),
    ("Clamp Force %", ["clamp_force_pct", "CLAMP_FORCE__value", "clamp_force"]),
    ("Clamp Tonnage", ["clamp_tonnage", "CLAMP_TONNAGE_MN_value"]),
    ("Cooling Step", ["curing_time", "COOLING_step_value_sec", "cooling_step"]),
    ("Deacc Position", ["deaccel_point", "DEACC_POSITION_1_mm_value", "deacc_position"]),
    (
        "Die Close Core In Time",
        ["die_close_core_in_time", "DIE-CLOSE CORE IN TIME", "DIE_CLOSE_CORE_IN_step_value_sec"],
    ),
    (
        "Die Open Core Out Time",
        ["die_open_core_out_time", "DIE_OPEN_CORE_OUT_step_value_sec"],
    ),
    ("Ejecter Step Time", ["ejector_time", "EJECTOR_step_value_sec", "ejecter_step_time"]),
    ("Extractor Step Time", ["extract_time", "EXTRACTOR_step_value_sec", "extractor_step_time"]),
    (
        "Intensification Pressure",
        ["intensification_acc_pressure", "INTESIFICAITON_ACC_PRESSUREvalue", "intensification_pressure"],
    ),
    (
        "Intensification Time",
        ["intensification_time", "INTESIFICAITON_TIME_msec_value"],
    ),
    ("Metal Pressure", ["metal_pressure", "MATEL_PRESSURE_Mpa_value"]),
    ("Metal Temp", ["furnace_metal_temp", "METAL_TEMP_value", "metal_temp"]),
    ("Poring Step Time", ["pouring_time", "POURING_step_value_sec", "poring_step_time"]),
    ("Shot Acc Pressure", ["shot_acc_pressure", "SHOT_ACC_PRESSURE_value"]),
    ("Shot Fwd Step Time", ["shot_fwd_time", "SHOT_FWD_step_value_sec", "shot_fwd_step_time"]),
    ("Speed 1", ["v1_speed", "SPEED_1_m_sec_value", "speed_1"]),
    ("Speed 2", ["v2_speed", "SPEED_2_m_sec_value", "speed_2"]),
    ("Speed 3", ["v3_speed", "SPEED_3_m_sec_value", "speed_3"]),
    ("Speed 4", ["v4_speed", "SPEED_4_m_sec_value", "speed_4"]),
    ("Spray Time", ["spray_time", "SPRAY_step_value_sec"]),
    ("Total Cycle Time", ["cycle_time", "cycletime_value_sec", "total_cycle_time"]),
]

REPORT_PARAMETER_UNITS: Dict[str, str] = {
    "Acc Position 1": "mm",
    "Biscuit Thickness": "mm",
    "Clamp Force %": "%",
    "Clamp Tonnage": "T",
    "Cooling Step": "sec",
    "Deacc Position": "mm",
    "Die Close Core In Time": "sec",
    "Die Open Core Out Time": "sec",
    "Ejecter Step Time": "sec",
    "Extractor Step Time": "sec",
    "Intensification Pressure": "MPa",
    "Intensification Time": "msec",
    "Metal Pressure": "MPa",
    "Metal Temp": "°C",
    "Poring Step Time": "sec",
    "Shot Acc Pressure": "MPa",
    "Shot Fwd Step Time": "sec",
    "Speed 1": "m/sec",
    "Speed 2": "m/sec",
    "Speed 3": "m/sec",
    "Speed 4": "m/sec",
    "Spray Time": "sec",
    "Total Cycle Time": "sec",
}

TARGET_DEFECT_KEYS = ["Blow_Hole", "Non_filling", "Porosity", "Shrinkage", "Chipoff", "Crack"]

# India Standard Time (no DST) — report timestamps and production days are IST based.
IST = timezone(timedelta(hours=5, minutes=30), "IST")
PRODUCTION_DAY_START_HOUR = 6
INSPECTION_OVERDUE_HOURS = 72

_ALIAS_TO_DISPLAY: Dict[str, str] = {}
for _p_name, _aliases in REPORT_PARAMETERS:
    _ALIAS_TO_DISPLAY[_p_name.lower()] = _p_name
    _ALIAS_TO_DISPLAY[_p_name.lower().replace(" ", "_")] = _p_name
    for _a in _aliases:
        _ALIAS_TO_DISPLAY[_a.lower()] = _p_name
        _ALIAS_TO_DISPLAY[_a.lower().replace(" ", "_")] = _p_name


def _normalize_uom(raw_uom: Optional[str], display_name: str) -> str:
    """Normalize DB UOM casing/units and fall back to canonical unit table."""
    default_uom = REPORT_PARAMETER_UNITS.get(display_name, "")
    if not raw_uom:
        return default_uom
    cleaned = str(raw_uom).strip()
    if not cleaned:
        return default_uom
    lower = cleaned.lower()
    if lower in ("mpa", "m.pa"):
        return "MPa"
    if lower in ("c", "°c", "degc", "celsius"):
        return "°C"
    if lower == "mn" and display_name == "Clamp Tonnage":
        return "T"
    if lower in ("s", "sec"):
        return "sec"
    if lower in ("m/s", "m/sec"):
        return "m/sec"
    return cleaned


def _invert_calibrated_prob(p_cal: float) -> float:
    """Recover implied raw uncalibrated model score from Bayesian-shifted stored probability."""
    if p_cal <= 0.0:
        return 0.0
    if p_cal >= 1.0:
        return 1.0
    if not PREDICTION_CALIBRATION_ENABLED:
        return float(p_cal)
    k = float(PREDICTION_CALIBRATION_K or 0.0)
    if k <= 0.0 or k == 1.0:
        return float(p_cal)
    denom = float(p_cal) + k * (1.0 - float(p_cal))
    return float(p_cal) / denom if denom > 0.0 else float(p_cal)


def _classify_inspection_state(
    raw_status: Optional[str],
    has_actual_defect: bool,
    mfg_on_ist: Any,
    now_ist: Optional[datetime] = None,
) -> Tuple[str, str]:
    """
    Return (normalized_status, inspection_state) separating traceability status
    from inspection completeness & 72h SLA overdue status.
    """
    norm_status = str(raw_status).strip().upper() if raw_status is not None and str(raw_status).strip() else "UNKNOWN"
    if norm_status in ("IN PROGRESS", "IN-PROGRESS"):
        norm_status = "IN_PROGRESS"

    if has_actual_defect:
        if norm_status == "IN_PROGRESS":
            return norm_status, "PRELIMINARY_DEFECT_IN_PROGRESS"
        if norm_status == "OK":
            return norm_status, "STATUS_MISMATCH"
        return norm_status, "CONFIRMED_DEFECT"

    if norm_status == "OK":
        return norm_status, "CONFIRMED_OK"
    if norm_status == "NG":
        return norm_status, "STATUS_MISMATCH"
    if norm_status == "IN_PROGRESS":
        ref_now = now_ist or datetime.now(IST)
        if isinstance(mfg_on_ist, datetime):
            mfg_aware = _to_ist(mfg_on_ist)
            if (ref_now - mfg_aware) >= timedelta(hours=INSPECTION_OVERDUE_HOURS):
                return norm_status, "OVERDUE_INSPECTION"
        return norm_status, "PENDING_INSPECTION"
    return norm_status, "UNKNOWN"


def _to_ist(value):
    """Convert a DB timestamp (timestamptz) to IST for display."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(IST)
    return value


def _production_day(now_ist: datetime) -> date:
    """Production day is 06:00 -> 06:00 IST; before 06:00 it is still the previous day."""
    return (now_ist - timedelta(hours=PRODUCTION_DAY_START_HOUR)).date()


REPORT_UI_PREVIEW_LIMIT = 2000
REPORT_DEFAULT_PAGE_SIZE = 500
REPORT_MAX_EXPORT_ROWS = 50000
REPORT_XLSX_STREAM_THRESHOLD = 10000
REPORT_MAX_CUSTOM_DAYS = 31


def _production_day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, PRODUCTION_DAY_START_HOUR, tzinfo=IST)


def _parse_month_token(period: str) -> Optional[Tuple[int, int]]:
    normalized = (period or "").strip().lower()
    if normalized.startswith("month:"):
        normalized = normalized[6:].strip()
    if len(normalized) == 7 and normalized[4] == "-":
        try:
            y, m = int(normalized[:4]), int(normalized[5:7])
            if 1 <= m <= 12 and 2000 <= y <= 2100:
                return y, m
        except ValueError:
            return None
    return None


def _production_day_bounds(
    period: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> tuple[Optional[datetime], Optional[datetime]]:
    normalized_period = (period or "all").lower().strip()
    anchor = _production_day(datetime.now(IST))

    month_pair = _parse_month_token(normalized_period)
    if month_pair is not None:
        y, mo = month_pair
        first_day = date(y, mo, 1)
        next_month = date(y + 1, 1, 1) if mo == 12 else date(y, mo + 1, 1)
        return _production_day_start(first_day), _production_day_start(next_month)

    if normalized_period == "all":
        return None, _production_day_start(anchor + timedelta(days=1))
    if normalized_period == "today":
        return (
            _production_day_start(anchor),
            _production_day_start(anchor + timedelta(days=1)),
        )
    if normalized_period == "last_7_days":
        return (
            _production_day_start(anchor - timedelta(days=7)),
            _production_day_start(anchor + timedelta(days=1)),
        )
    if normalized_period == "last_month":
        return (
            _production_day_start(anchor - timedelta(days=30)),
            _production_day_start(anchor + timedelta(days=1)),
        )
    if normalized_period == "ytd":
        return (
            _production_day_start(date(anchor.year, 1, 1)),
            _production_day_start(anchor + timedelta(days=1)),
        )
    if normalized_period == "custom":
        start = _production_day_start(date.fromisoformat(str(start_date)[:10])) if start_date else None
        end = _production_day_start(date.fromisoformat(str(end_date)[:10]) + timedelta(days=1)) if end_date else None
        return start, end
    return None, None


def validate_report_period(
    period: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    for_export: bool = False,
) -> Tuple[bool, Optional[str]]:
    """
    Validate report period.
    - UI preview enforces <=31 days for fast interactive loading.
    - Exports (for_export=True) allow all-time, YTD, and multi-month custom ranges.
    """
    p = (period or "").strip().lower()
    if p in ("all", "ytd", ""):
        if for_export:
            return True, None
        return (
            False,
            "UI table preview is scoped to 1 month at a time to keep browser rendering fast. Select a month, or use Export Complete History for All Time / YTD.",
        )
    if p == "custom":
        if not start_date or not end_date:
            return (
                False,
                "Please select both From and To dates to load Custom Range reports.",
            )
        try:
            d1 = date.fromisoformat(str(start_date)[:10])
            d2 = date.fromisoformat(str(end_date)[:10])
        except ValueError:
            return False, "Invalid custom date format. Expected YYYY-MM-DD."
        if d2 < d1:
            return False, "Custom Range 'To' date cannot be earlier than 'From' date."
        span_days = (d2 - d1).days + 1
        if not for_export and span_days > REPORT_MAX_CUSTOM_DAYS:
            return (
                False,
                f"Selected Custom Range spans {span_days} days. UI preview is limited to {REPORT_MAX_CUSTOM_DAYS} days; use Complete History Export for multi-month ranges.",
            )
        return True, None
    if p in ("today", "last_7_days", "last_month") or _parse_month_token(p) is not None:
        return True, None
    return False, f"Unsupported report period '{period}'. Please select a valid period."


def fetch_available_report_months(limit_months: int = 24) -> List[MonthOption]:
    """Return distinct YYYY-MM production months available in rico.part (newest first)."""
    conn = _get_db_conn()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT
                        TO_CHAR((manufactored_on AT TIME ZONE 'Asia/Kolkata') - INTERVAL '6 hours', 'YYYY-MM') AS ym
                    FROM rico.part
                    WHERE manufactored_on IS NOT NULL
                    ORDER BY ym DESC
                    LIMIT %s;
                    """,
                    (limit_months,),
                )
                rows = cur.fetchall()
            months: List[MonthOption] = []
            for (ym,) in rows:
                if not ym:
                    continue
                try:
                    label = datetime.strptime(str(ym), "%Y-%m").strftime("%B %Y")
                    months.append(MonthOption(value=str(ym), label=label))
                except ValueError:
                    continue
            if months:
                return months
        except Exception as exc:
            logger.warning("Could not fetch available report months: %s", exc)
        finally:
            conn.close()

    # Fallback: last 6 calendar months from today IST
    anchor = _production_day(datetime.now(IST))
    fallback: List[MonthOption] = []
    cur_y, cur_m = anchor.year, anchor.month
    for _ in range(6):
        ym = f"{cur_y:04d}-{cur_m:02d}"
        label = date(cur_y, cur_m, 1).strftime("%B %Y")
        fallback.append(MonthOption(value=ym, label=label))
        cur_m -= 1
        if cur_m == 0:
            cur_m = 12
            cur_y -= 1
    return fallback


def count_report_matching_parts(
    die: Optional[str] = None,
    machine: Optional[str] = None,
    client: Optional[str] = None,
    period: str = "last_month",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> int:
    """Fast pre-flight COUNT(*) of matching parts before loading full report payloads."""
    conn = _get_db_conn()
    if not conn:
        return 0
    try:
        conditions = ["p.id_part IS NOT NULL"]
        params: List[Any] = []
        start_bound, end_bound = _production_day_bounds(period, start_date, end_date)
        if die and die != "All":
            conditions.append("p.id_die = %s")
            params.append(die)
        if machine and machine != "All":
            conditions.append("(p.id_machine::text = %s OR m.name = %s)")
            params.extend([machine, machine])
        if client and client != "All":
            conditions.append("c.name = %s")
            params.append(client)
        if start_bound is not None:
            conditions.append("p.manufactored_on >= %s")
            params.append(start_bound)
        if end_bound is not None:
            conditions.append("p.manufactored_on < %s")
            params.append(end_bound)

        where_str = f"WHERE {' AND '.join(conditions)}"
        query = f"""
            SELECT COUNT(*)
            FROM rico.part p
            LEFT JOIN rico.machine m ON p.id_machine::text = m.id_machine::text
            LEFT JOIN rico.client c ON p.id_client = c.id_client
            {where_str};
        """
        with conn.cursor() as cur:
            cur.execute(query, tuple(params))
            row = cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as exc:
        logger.warning("Failed counting matching report parts: %s", exc)
        return 0
    finally:
        conn.close()


def _get_db_conn():
    try:
        return psycopg2.connect(**DB_CONFIG)
    except Exception as exc:
        logger.warning("Could not connect to PostgreSQL for reports: %s", exc)
        return None


def fetch_prescribed_parameters(
    die: Optional[str] = None,
    machine: Optional[str] = None,
    client: Optional[str] = None,
    period: str = "all",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    include_full_history: bool = False,
) -> List[PrescribedParameterRow]:
    """
    Retrieve die-wise and machine-wise prescribed parameter calibrations with
    effective dates, units (UOM), active status, and linked part counts.

    Includes any prescription that is:
      - created/effective during the selected period, OR
      - actively referenced by parts (p.id_calibration_used) manufactured in the period, OR
      - all historical versions when include_full_history=True.
    """
    conn = _get_db_conn()
    records: List[PrescribedParameterRow] = []
    start_bound, end_bound = _production_day_bounds(period, start_date, end_date)
    date_filter_active = (period or "all").lower() != "all"

    if conn:
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'rico' AND table_name IN ('die_calibration', 'calibration_parameter');"
            )
            dc_cols = set()
            cp_cols = set()
            for tname, cname in cur.fetchall():
                if tname.lower() == "die_calibration":
                    dc_cols.add(cname.lower())
                elif tname.lower() == "calibration_parameter":
                    cp_cols.add(cname.lower())

            eff_expr = (
                "COALESCE(dc.calibration_date, dc.created_at, NOW())"
                if "calibration_date" in dc_cols
                else "COALESCE(dc.created_at, NOW())"
            )
            uom_expr = 'cp."UOM"' if "uom" in cp_cols else "NULL as uom"

            dc_conditions = ["1=1"]
            dc_params: List[Any] = []
            if die and die != "All":
                dc_conditions.append("dc.id_die = %s")
                dc_params.append(die)
            if machine and machine != "All":
                dc_conditions.append("(dc.id_machine::text = %s OR m.name = %s)")
                dc_params.extend([machine, machine])

            part_conditions = ["p.id_calibration_used IS NOT NULL"]
            part_params: List[Any] = []
            if die and die != "All":
                part_conditions.append("p.id_die = %s")
                part_params.append(die)
            if machine and machine != "All":
                part_conditions.append("(p.id_machine::text = %s OR pm.name = %s)")
                part_params.extend([machine, machine])
            if client and client != "All":
                part_conditions.append("pc.name = %s")
                part_params.append(client)
            if start_bound is not None:
                part_conditions.append("p.manufactored_on >= %s")
                part_params.append(start_bound)
            if end_bound is not None:
                part_conditions.append("p.manufactored_on < %s")
                part_params.append(end_bound)

            outer_conditions = ["1=1"]
            outer_params: List[Any] = []
            if not include_full_history and date_filter_active and (start_bound is not None or end_bound is not None):
                overlap_parts = []
                if end_bound is not None:
                    overlap_parts.append("cv.eff_from < %s")
                    outer_params.append(end_bound)
                if start_bound is not None:
                    overlap_parts.append("(cv.eff_to IS NULL OR cv.eff_to > %s)")
                    outer_params.append(start_bound)
                overlap_sql = f"({' AND '.join(overlap_parts)})" if overlap_parts else "TRUE"
                outer_conditions.append(f"({overlap_sql} OR COALESCE(pl.linked_count, 0) > 0)")

            limit_clause = f"LIMIT {int(limit) * 30}" if limit is not None else ""

            query = f"""
                WITH calib_versions AS (
                    SELECT
                        dc.id_calibration,
                        dc.id_die,
                        COALESCE(m.name, dc.id_machine::text, 'UBE 850T-2') AS machine_name,
                        COALESCE(dc.created_at, NOW()) AS date_provided,
                        {eff_expr} AS eff_from,
                        LEAD({eff_expr}) OVER (
                            PARTITION BY dc.id_die, COALESCE(dc.id_machine::text, '')
                            ORDER BY {eff_expr} ASC, dc.id_calibration ASC
                        ) AS eff_to
                    FROM rico.die_calibration dc
                    LEFT JOIN rico.machine m ON dc.id_machine::text = m.id_machine::text
                    WHERE {' AND '.join(dc_conditions)}
                ),
                part_links AS (
                    SELECT
                        p.id_calibration_used AS id_calibration,
                        COUNT(*) AS linked_count
                    FROM rico.part p
                    LEFT JOIN rico.machine pm ON p.id_machine::text = pm.id_machine::text
                    LEFT JOIN rico.client pc ON p.id_client = pc.id_client
                    WHERE {' AND '.join(part_conditions)}
                    GROUP BY p.id_calibration_used
                )
                SELECT
                    cv.id_calibration,
                    cv.id_die,
                    cv.machine_name,
                    cv.date_provided,
                    cv.eff_from,
                    cv.eff_to,
                    COALESCE(pl.linked_count, 0) AS linked_count,
                    cp.parameter_name,
                    cp.baseline,
                    cp.lower_tolerance,
                    cp.upper_tolerance,
                    {uom_expr}
                FROM calib_versions cv
                LEFT JOIN part_links pl ON pl.id_calibration = cv.id_calibration
                LEFT JOIN rico.calibration_parameter cp ON cv.id_calibration = cp.id_calibration
                WHERE {' AND '.join(outer_conditions)}
                ORDER BY cv.eff_from DESC, cv.id_calibration DESC, cp.parameter_name
                {limit_clause};
            """
            cur.execute(query, tuple(dc_params + part_params + outer_params))
            rows = cur.fetchall()

            def _fmt_ts(ts_val: Any) -> str:
                if ts_val is None:
                    return ""
                ist_val = _to_ist(ts_val)
                return ist_val.strftime("%Y-%m-%d %H:%M") if hasattr(ist_val, "strftime") else str(ist_val)

            # Group rows by id_calibration
            grouped: Dict[int, Dict[str, Any]] = {}
            for row in rows:
                (
                    calib_id,
                    die_id,
                    machine_name,
                    date_prov,
                    eff_from,
                    eff_to,
                    linked_count,
                    param_name,
                    baseline,
                    lower_tol,
                    upper_tol,
                    raw_uom,
                ) = row
                if calib_id not in grouped:
                    presc_id = str(calib_id)
                    grouped[calib_id] = {
                        "machine_id": machine_name or "UBE 850T-2",
                        "die_id": die_id or "S18",
                        "prescription_id": presc_id,
                        "date_provided": _fmt_ts(date_prov),
                        "effective_from": _fmt_ts(eff_from),
                        "effective_to": _fmt_ts(eff_to) if eff_to is not None else "Current (Active)",
                        "is_active": eff_to is None,
                        "parts_linked_count": int(linked_count or 0),
                        "raw_params": {},
                    }
                if param_name:
                    grouped[calib_id]["raw_params"][param_name.strip().lower()] = {
                        "min": round(float(lower_tol), 2) if lower_tol is not None else "-",
                        "mean": round(float(baseline), 2) if baseline is not None else "-",
                        "max": round(float(upper_tol), 2) if upper_tol is not None else "-",
                        "uom": raw_uom,
                    }

            for calib_id, item in grouped.items():
                param_dict: Dict[str, ParameterMinMeanMax] = {}
                unit_map: Dict[str, str] = {}
                for display_name, aliases in REPORT_PARAMETERS:
                    val_obj = None
                    for alias in aliases:
                        if alias.lower() in item["raw_params"]:
                            val_obj = item["raw_params"][alias.lower()]
                            break
                    norm_unit = _normalize_uom(val_obj.get("uom") if val_obj else None, display_name)
                    unit_map[display_name] = norm_unit
                    if val_obj:
                        param_dict[display_name] = ParameterMinMeanMax(
                            min=val_obj["min"],
                            mean=val_obj["mean"],
                            max=val_obj["max"],
                            unit=norm_unit,
                        )
                    else:
                        param_dict[display_name] = ParameterMinMeanMax(unit=norm_unit)

                records.append(
                    PrescribedParameterRow(
                        machine_id=item["machine_id"],
                        die_id=item["die_id"],
                        prescription_id=item["prescription_id"],
                        date_provided=item["date_provided"],
                        effective_from=item["effective_from"] or item["date_provided"],
                        effective_to=item["effective_to"],
                        is_active=item["is_active"],
                        parts_linked_count=item["parts_linked_count"],
                        units=unit_map,
                        parameters=param_dict,
                    )
                )
            cur.close()
            conn.close()
        except Exception as exc:
            logger.warning("Error fetching calibration parameters from DB: %s", exc)
            if conn:
                conn.close()

    # Fallback default calibration sample only when DB is offline / empty on unfiltered view
    if not records and not date_filter_active:
        target_dies = [die] if die and die != "All" else ["S18", "S17"]
        for d in target_dies:
            p_dict: Dict[str, ParameterMinMeanMax] = {}
            unit_map = {}
            for name, _ in REPORT_PARAMETERS:
                u = REPORT_PARAMETER_UNITS.get(name, "")
                unit_map[name] = u
                p_dict[name] = ParameterMinMeanMax(min=10.0, mean=12.5, max=15.0, unit=u)
            now_str = datetime.now(IST).strftime("%Y-%m-%d 08:30")
            records.append(
                PrescribedParameterRow(
                    machine_id=str(machine) if machine and machine != "All" else "UBE 850T-2",
                    die_id=str(d),
                    prescription_id="75",
                    date_provided=now_str,
                    effective_from=now_str,
                    effective_to="Current (Active)",
                    is_active=True,
                    parts_linked_count=0,
                    units=unit_map,
                    parameters=p_dict,
                )
            )

    return records


def fetch_part_defect_comparisons(
    die: Optional[str] = None,
    machine: Optional[str] = None,
    client: Optional[str] = None,
    period: str = "all",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    include_parameters: bool = True,
) -> List[PartDefectComparisonRow]:
    """
    Fetch parts with their predicted defect probabilities and actual recorded defects.
    """
    conn = _get_db_conn()
    db_connected = conn is not None
    records: List[PartDefectComparisonRow] = []

    if conn:
        try:
            cur = conn.cursor()
            conditions = ["p.id_part IS NOT NULL"]
            params: List[Any] = []
            start_bound, end_bound = _production_day_bounds(period, start_date, end_date)

            if die and die != "All":
                conditions.append("p.id_die = %s")
                params.append(die)
            if machine and machine != "All":
                conditions.append("(p.id_machine::text = %s OR m.name = %s)")
                params.extend([machine, machine])
            if client and client != "All":
                conditions.append("c.name = %s")
                params.append(client)

            if start_bound is not None:
                conditions.append("p.manufactored_on >= %s")
                params.append(start_bound)
            if end_bound is not None:
                conditions.append("p.manufactored_on < %s")
                params.append(end_bound)

            where_str = f"WHERE {' AND '.join(conditions)}"
            limit_str = f"LIMIT {int(limit)}" if limit is not None else ""

            # Check available columns in rico.part safely (without altering DB)
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'rico' AND table_name = 'part';"
            )
            part_col_names = {row[0].lower() for row in cur.fetchall()}
            customer_qr_expr = "p.customer_qr" if "customer_qr" in part_col_names else "NULL as customer_qr"
            status_expr = "p.status" if "status" in part_col_names else "NULL as status"

            query = f"""
                SELECT 
                    p.id_part,
                    p.id_die,
                    COALESCE(m.name, p.id_machine::text, 'UBE 850T-2') as machine_name,
                    p.manufactored_on,
                    {customer_qr_expr},
                    p.id_calibration_used,
                    {status_expr}
                FROM rico.part p
                LEFT JOIN rico.machine m ON p.id_machine::text = m.id_machine::text
                LEFT JOIN rico.client c ON p.id_client = c.id_client
                {where_str}
                ORDER BY p.manufactored_on DESC
                {limit_str};
            """
            cur.execute(query, tuple(params))
            parts = cur.fetchall()

            if parts:
                part_ids = [r[0] for r in parts]

                # 1. Fetch actual recorded shop-floor defects from rico.part_quality
                #    Exclude disabled rows, blank defect_type, and PLC communication entries.
                cur.execute(
                    """
                    SELECT id_part, defect_type
                    FROM rico.part_quality
                    WHERE enabled IS TRUE AND id_part = ANY(%s)
                      AND defect_type IS NOT NULL
                      AND BTRIM(defect_type) <> ''
                      AND UPPER(defect_type) NOT LIKE 'PLC_COMM%%';
                    """,
                    (part_ids,),
                )
                actual_defects_map: Dict[str, List[str]] = {}
                for pid, dtype in cur.fetchall():
                    cleaned_dt = (dtype or "").strip().lower()
                    if cleaned_dt:
                        actual_defects_map.setdefault(pid, []).append(cleaned_dt)

                # 2. Fetch AI defect predictions AND Parameter Health columns from rico.part_quality_prediction
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'rico' AND table_name = 'part_quality_prediction';"
                )
                pqp_col_names = {row[0].lower() for row in cur.fetchall()}

                pqp_mv_expr = "monitor_verdict" if "monitor_verdict" in pqp_col_names else "NULL as monitor_verdict"
                pqp_oor_expr = "params_out_of_range" if "params_out_of_range" in pqp_col_names else "0 as params_out_of_range"
                pqp_pc_expr = "params_compared" if "params_compared" in pqp_col_names else "0 as params_compared"
                pqp_pt_expr = "params_total" if "params_total" in pqp_col_names else "0 as params_total"

                cur.execute(
                    f"""
                    SELECT
                        id_part,
                        defect_type,
                        defect_probability,
                        {pqp_mv_expr},
                        {pqp_oor_expr},
                        {pqp_pc_expr},
                        {pqp_pt_expr}
                    FROM rico.part_quality_prediction 
                    WHERE id_part = ANY(%s);
                    """,
                    (part_ids,),
                )
                pred_map: Dict[str, Dict[str, float]] = {}
                pqp_oor_map: Dict[str, Dict[str, Any]] = {}
                for row in cur.fetchall():
                    pid = row[0]
                    dtype = (row[1] or "").lower()
                    prob = float(row[2]) if row[2] is not None else 0.0
                    mv_val = str(row[3] or "").strip().upper()
                    oor_val = int(row[4] or 0)
                    compared_val = int(row[5] or 0)
                    total_val = int(row[6] or 0)

                    if pid not in pred_map:
                        pred_map[pid] = {}
                    pred_map[pid][dtype] = prob

                    if pid not in pqp_oor_map:
                        pqp_oor_map[pid] = {
                            "monitor_verdict": mv_val,
                            "params_out_of_range": oor_val,
                            "params_compared": compared_val,
                            "params_total": total_val,
                        }
                    else:
                        if mv_val and not pqp_oor_map[pid]["monitor_verdict"]:
                            pqp_oor_map[pid]["monitor_verdict"] = mv_val
                        if oor_val and not pqp_oor_map[pid]["params_out_of_range"]:
                            pqp_oor_map[pid]["params_out_of_range"] = oor_val
                        if compared_val and not pqp_oor_map[pid]["params_compared"]:
                            pqp_oor_map[pid]["params_compared"] = compared_val
                        if total_val and not pqp_oor_map[pid]["params_total"]:
                            pqp_oor_map[pid]["params_total"] = total_val

                # 3. Fetch all 23 actual parameters for parts (needed for Excel export, skipped for lightweight UI preview)
                part_params_map: Dict[str, Dict[str, Any]] = {}
                if include_parameters:
                    try:
                        cur.execute(
                            """
                            SELECT *
                            FROM rico.vw_part_operating_parameters_wide
                            WHERE id_part = ANY(%s);
                            """,
                            (part_ids,),
                        )
                        col_names = [desc[0].lower() for desc in cur.description]
                        for r in cur.fetchall():
                            r_dict = dict(zip(col_names, r))
                            pid = str(r_dict.get("id_part"))
                            part_params_map[pid] = {}
                            for p_name, aliases in REPORT_PARAMETERS:
                                val = None
                                for alias in aliases:
                                    c_name = alias.lower().replace(" ", "_")
                                    if c_name in r_dict and r_dict[c_name] is not None:
                                        try:
                                            val = round(float(r_dict[c_name]), 2)
                                        except (TypeError, ValueError):
                                            val = r_dict[c_name]
                                        break
                                part_params_map[pid][p_name] = val
                    except Exception:
                        # Fallback if view is not yet created in the DB: query raw operating_parameter
                        if conn and hasattr(conn, "rollback"):
                            try:
                                conn.rollback()
                            except Exception:
                                pass
                        try:
                            cur.execute(
                                """
                                SELECT id_part, parameter_name, value
                                FROM rico.operating_parameter
                                WHERE id_part = ANY(%s);
                                """,
                                (part_ids,),
                            )
                            alias_to_display = {}
                            for p_name, aliases in REPORT_PARAMETERS:
                                for a in aliases:
                                    alias_to_display[a.lower()] = p_name
                                    alias_to_display[a.lower().replace(" ", "_")] = p_name

                            for pid, pname, val in cur.fetchall():
                                pid_str = str(pid)
                                if pid_str not in part_params_map:
                                    part_params_map[pid_str] = {}
                                clean_pname = (pname or "").lower().strip()
                                disp = alias_to_display.get(clean_pname) or alias_to_display.get(clean_pname.replace(" ", "_"))
                                if disp and val is not None:
                                    try:
                                        part_params_map[pid_str][disp] = round(float(val), 2)
                                    except (TypeError, ValueError):
                                        part_params_map[pid_str][disp] = val
                        except Exception as e_fallback:
                            logger.warning("Could not fetch parameter fallback: %s", e_fallback)

                now_ist = datetime.now(IST)
                today_str = now_ist.strftime("%Y-%m-%d")

                for part_id, die_id, machine_name, mfg_on, cust_qr, calib_used, part_st in parts:
                    mfg_on = _to_ist(mfg_on)
                    mfg_date = mfg_on.strftime("%Y-%m-%d") if hasattr(mfg_on, "strftime") else str(mfg_on)[:10]
                    mfg_time = mfg_on.strftime("%H:%M:%S") if hasattr(mfg_on, "strftime") else "00:00:00"

                    # Map actual recorded defects from rico.part_quality
                    act_list = actual_defects_map.get(part_id, [])
                    has_actual_defect = len(act_list) > 0

                    def check_actual(names: Tuple[str, ...]) -> str:
                        return (
                            "1"
                            if any(
                                t in a.replace("-", "").replace("_", "").replace(" ", "")
                                for a in act_list
                                for t in names
                            )
                            else "0"
                        )

                    bh_flag = check_actual(("blowhole",))
                    nf_flag = check_actual(("nonfilling", "prefilling"))
                    po_flag = check_actual(("porosity",))
                    sh_flag = check_actual(("shrinkage",))
                    ch_flag = check_actual(("chipoff",))
                    cr_flag = check_actual(("crack",))
                    matched_any_target = any(f == "1" for f in (bh_flag, nf_flag, po_flag, sh_flag, ch_flag, cr_flag))
                    other_flag = "1" if (has_actual_defect and not matched_any_target) else "0"

                    norm_status, inspection_state = _classify_inspection_state(
                        part_st, has_actual_defect, mfg_on, now_ist=now_ist
                    )

                    recorded_data = DefectRecordedMap(
                        ok="DEFECT" if has_actual_defect else norm_status,
                        blow_hole=bh_flag,
                        non_filling=nf_flag,
                        porosity=po_flag,
                        shrinkage=sh_flag,
                        chip_off=ch_flag,
                        crack=cr_flag,
                        other=other_flag,
                    )

                    # --- Parameter Health & Out-of-Range values from rico.part_quality_prediction ---
                    pqp_info = pqp_oor_map.get(part_id, {})
                    part_oor = int(pqp_info.get("params_out_of_range") or 0)
                    part_compared = int(pqp_info.get("params_compared") or 0)
                    part_total = int(pqp_info.get("params_total") or 0)
                    part_mv = str(pqp_info.get("monitor_verdict") or "").strip().upper()
                    preds = pred_map.get(part_id, {})
                    is_scanned = (part_compared > 0) or bool(part_mv) or bool(preds)

                    max_cal_prob = max((float(v) for v in preds.values()), default=0.0)
                    max_cal_pct = round(max_cal_prob * 100.0, 1)
                    max_raw_pct = round(_invert_calibrated_prob(max_cal_prob) * 100.0, 1) if max_cal_prob > 0 else 0.0

                    # --- Predicted defect logic (unchanged dual-gate rule) ---
                    # Threshold: 60% probability AND >= 4 parameters out of range
                    DEFECT_PROB_THRESHOLD = 0.60
                    OOR_GATE = 4

                    if not is_scanned:
                        predicted_data = DefectPredictionMap(
                            ok="NOT SCANNED",
                            blow_hole="—",
                            non_filling="—",
                            porosity="—",
                            shrinkage="—",
                            chip_off="—",
                            crack="—",
                        )
                    else:
                        any_high_prob = any(p > DEFECT_PROB_THRESHOLD for p in preds.values())
                        gates_passed = any_high_prob and (part_oor >= OOR_GATE)

                        def format_pred(name: str) -> str:
                            """Always show probability; 1/0 reflects the probability threshold,
                            while the overall DEFECT verdict uses the dual gate."""
                            p_val = preds.get(name.lower(), 0.0)
                            flag = "1" if p_val > DEFECT_PROB_THRESHOLD else "0"
                            return f"{flag} ({int(p_val * 100)}%)"

                        predicted_data = DefectPredictionMap(
                            # Overall verdict requires BOTH: prob > 60% AND params_oor >= 4
                            ok="DEFECT" if gates_passed else "OK",
                            blow_hole=format_pred("blow_hole"),
                            non_filling=format_pred("non_filling"),
                            porosity=format_pred("porosity"),
                            shrinkage=format_pred("shrinkage"),
                            chip_off=format_pred("chipoff"),
                            crack=format_pred("crack"),
                        )

                    customer_qr_val = str(cust_qr).strip() if cust_qr else ""
                    prescription_id_val = str(calib_used).strip() if calib_used is not None else ""

                    records.append(
                        PartDefectComparisonRow(
                            source="Neuriot labs",
                            today_date=today_str,
                            machine_id=machine_name or "UBE 850T-2",
                            die_id=die_id or "S18",
                            manufactured_date=mfg_date,
                            manufactured_time=mfg_time,
                            part_serial=str(part_id),
                            customer_qr=customer_qr_val,
                            status=norm_status,
                            inspection_state=inspection_state,
                            prescription_id=prescription_id_val,
                            predicted=predicted_data,
                            recorded=recorded_data,
                            monitor_verdict=part_mv,
                            params_out_of_range=part_oor,
                            params_compared=part_compared,
                            params_total=part_total,
                            max_calibrated_prob_pct=max_cal_pct,
                            max_implied_raw_prob_pct=max_raw_pct,
                            parameters=part_params_map.get(str(part_id), {}),
                        )
                    )

            cur.close()
            conn.close()
        except Exception as exc:
            logger.warning("Error fetching defect comparison records from DB: %s", exc)
            if conn:
                conn.close()

    # Fallback sample rows only if DB is offline — reflects new dual-gate logic (60% + >=4 OOR)
    if not records and not db_connected:
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        now_time = datetime.now(IST)
        # (serial, pred_type, rec_type, monitor_verdict, params_oor)
        # Dual gate: predicted DEFECT only when pred_type set AND params_oor >= 4
        sample_configs = [
            ("1104135924619", None,          None,          "PASS", 1),   # OK — low OOR
            ("1104135824618", "blow_hole",    "blow_hole",   "FAIL", 5),   # GAIN — both gates pass
            ("1104135724617", None,          None,          "PASS", 2),   # OK — low OOR
            ("1104135524616", "non_filling", "non_filling", "FAIL", 6),   # GAIN — both gates pass
            ("1104135424615", None,          None,          "PASS", 3),   # OK — below OOR threshold
            ("1104135324614", "porosity",    None,          "PASS", 2),   # LOSS — high prob but OOR < 4, so not flagged DEFECT
        ]
        for i, (serial, pred_type, rec_type, mv, oor) in enumerate(sample_configs):
            # Dual gate: overall DEFECT only when both prob > 60% AND params_oor >= 4
            is_def_predicted = pred_type is not None and oor >= 4

            pred_map_fb = DefectPredictionMap(ok="DEFECT" if is_def_predicted else "OK")
            rec_map_fb = DefectRecordedMap(ok="DEFECT" if rec_type else "OK")

            if pred_type == "blow_hole":
                pred_map_fb.blow_hole = "1 (82%)"
            elif pred_type == "non_filling":
                pred_map_fb.non_filling = "1 (74%)"
            elif pred_type == "porosity":
                pred_map_fb.porosity = "1 (68%)"

            if rec_type == "blow_hole":
                rec_map_fb.blow_hole = "1"
            elif rec_type == "non_filling":
                rec_map_fb.non_filling = "1"

            records.append(
                PartDefectComparisonRow(
                    source="Neuriot labs",
                    today_date=today_str,
                    machine_id=machine if machine and machine != "All" else "UBE 850T-2",
                    die_id=die if die and die != "All" else "S18",
                    manufactured_date=today_str,
                    manufactured_time=(now_time - timedelta(minutes=i * 2)).strftime("%H:%M:%S"),
                    part_serial=serial,
                    customer_qr="",
                    status="OK" if not rec_type else "NG",
                    inspection_state="CONFIRMED_DEFECT" if rec_type else "CONFIRMED_OK",
                    prescription_id="75",
                    predicted=pred_map_fb,
                    recorded=rec_map_fb,
                    monitor_verdict=mv,
                    params_out_of_range=oor,
                    params_compared=23,
                    params_total=23,
                    max_calibrated_prob_pct=82.0 if pred_type == "blow_hole" else (74.0 if pred_type == "non_filling" else (68.0 if pred_type == "porosity" else 0.0)),
                    max_implied_raw_prob_pct=82.0 if pred_type == "blow_hole" else (74.0 if pred_type == "non_filling" else (68.0 if pred_type == "porosity" else 0.0)),
                    parameters={p_name: 0.0 for p_name, _ in REPORT_PARAMETERS},
                )
            )

    return records


def compute_report_filter_counts(
    part_defect_records: List[PartDefectComparisonRow],
) -> ReportFilterCounts:
    """Compute reconciled full-period counts across all status, SLA, and scan buckets."""
    counts = ReportFilterCounts(total_parts=len(part_defect_records))
    for r in part_defect_records:
        rec_ok = str(r.recorded.ok).strip().upper()
        st = str(r.status or "").strip().upper()
        ins = str(r.inspection_state or "").strip().upper()
        pred_ok = str(r.predicted.ok).strip().upper()

        if rec_ok == "OK":
            counts.recorded_ok += 1
        elif rec_ok == "DEFECT":
            counts.recorded_defect += 1
            if st == "IN_PROGRESS" or ins == "PRELIMINARY_DEFECT_IN_PROGRESS":
                counts.recorded_defect_in_progress += 1
        elif st == "IN_PROGRESS":
            counts.recorded_in_progress += 1
            if ins == "OVERDUE_INSPECTION":
                counts.overdue_inspection += 1
            else:
                counts.pending_inspection += 1
        else:
            counts.recorded_unknown += 1

        if ins == "STATUS_MISMATCH":
            counts.status_mismatch += 1

        if pred_ok == "NOT SCANNED":
            counts.not_scanned += 1
        elif pred_ok == "DEFECT":
            counts.predicted_defect += 1
            counts.scanned_parts += 1
        else:
            counts.predicted_ok += 1
            counts.scanned_parts += 1

    counts.coverage_pct = (
        round((counts.scanned_parts / counts.total_parts) * 100.0, 1)
        if counts.total_parts > 0
        else 0.0
    )
    return counts


def filter_part_defect_records(
    part_defect_records: List[PartDefectComparisonRow],
    search: Optional[str] = None,
    recorded_status: str = "ALL",
    predicted_status: str = "ALL",
    defect_category: str = "ALL",
) -> List[PartDefectComparisonRow]:
    """Filter part comparison records across the complete period."""
    q = (search or "").strip().lower()
    rec_f = (recorded_status or "ALL").strip().upper()
    pred_f = (predicted_status or "ALL").strip().upper()
    cat_f = (defect_category or "ALL").strip().lower()

    out: List[PartDefectComparisonRow] = []
    for r in part_defect_records:
        r_rec = str(r.recorded.ok).strip().upper()
        r_st = str(r.status or "").strip().upper()
        r_ins = str(r.inspection_state or "").strip().upper()
        r_pred = str(r.predicted.ok).strip().upper()

        if rec_f != "ALL":
            if rec_f == "OK" and r_rec != "OK":
                continue
            elif rec_f == "DEFECT" and r_rec != "DEFECT":
                continue
            elif rec_f == "IN_PROGRESS" and not (r_st == "IN_PROGRESS" and r_rec != "DEFECT"):
                continue
            elif rec_f == "PENDING" and r_ins != "PENDING_INSPECTION":
                continue
            elif rec_f == "OVERDUE" and r_ins != "OVERDUE_INSPECTION":
                continue
            elif rec_f == "PRELIMINARY_DEFECT" and r_ins != "PRELIMINARY_DEFECT_IN_PROGRESS":
                continue
            elif rec_f == "UNKNOWN" and r_ins not in ("UNKNOWN", "STATUS_MISMATCH"):
                continue

        if pred_f != "ALL":
            if pred_f == "NOT_SCANNED" and r_pred != "NOT SCANNED":
                continue
            elif pred_f == "OK" and r_pred != "OK":
                continue
            elif pred_f == "DEFECT" and r_pred != "DEFECT":
                continue

        if cat_f != "all":
            rec_val = str(getattr(r.recorded, cat_f, "0")).strip()
            if not rec_val.startswith("1"):
                continue

        if q:
            haystack = (
                f"{r.part_serial} {r.customer_qr} {r.status} {r.inspection_state} "
                f"{r.prescription_id} {r.die_id} {r.machine_id}"
            ).lower()
            if q not in haystack:
                continue

        out.append(r)
    return out


def compute_prediction_accuracy(
    part_defect_records: List[PartDefectComparisonRow],
) -> PredictionAccuracyReport:
    """
    Calculate prediction accuracy across the target 6 defect types and part-level
    confusion matrix (OK vs DEFECT), reconciling 6-category target defects vs
    out-of-scope ("Other") defects and exposing missed defects (False Negatives).
    """
    defect_fields = [
        ("blow_hole", "Blow Hole"),
        ("crack", "Crack"),
        ("non_filling", "Non-filling"),
        ("porosity", "Porosity"),
        ("shrinkage", "Shrinkage"),
        ("chip_off", "Chip-off"),
    ]

    counts: Dict[str, Dict[str, int]] = {
        label: {"predicted": 0, "gains": 0, "losses": 0, "actual": 0, "missed": 0}
        for _, label in defect_fields
    }
    audit_rows: List[AccuracyPartAuditRow] = []
    missed_defects: List[AccuracyPartAuditRow] = []

    # Confusion matrix counters across scanned parts with completed outcomes
    total_parts_evaluated = 0
    unscanned_count = 0
    pending_inspection_count = 0
    actual_ok_count = 0
    actual_ng_count = 0
    actual_ng_in_scope_count = 0
    actual_ng_other_only_count = 0
    true_ok_count = 0
    false_ng_count = 0
    false_ok_count = 0
    true_ng_count = 0
    true_ng_in_scope_count = 0

    max_cal_pct = 0.0
    max_raw_pct = 0.0

    for r in part_defect_records:
        pred_verdict_str = str(r.predicted.ok).strip().upper()
        is_scanned = pred_verdict_str != "NOT SCANNED" and (
            (r.params_compared or 0) > 0 or bool(r.monitor_verdict) or pred_verdict_str in ("OK", "DEFECT")
        )
        if not is_scanned or pred_verdict_str == "NOT SCANNED":
            unscanned_count += 1
            continue

        if r.max_calibrated_prob_pct > max_cal_pct:
            max_cal_pct = r.max_calibrated_prob_pct
        if r.max_implied_raw_prob_pct > max_raw_pct:
            max_raw_pct = r.max_implied_raw_prob_pct

        verdict = str(r.recorded.ok).strip().upper()
        if verdict not in ("OK", "NG", "DEFECT"):
            pending_inspection_count += 1
            continue  # Scanned, but inspection still IN_PROGRESS / UNKNOWN.

        total_parts_evaluated += 1
        rec_ok = verdict == "OK"
        pred_ok = pred_verdict_str == "OK"

        has_in_scope_defect = any(
            str(getattr(r.recorded, field, "0")).strip().startswith("1")
            for field, _ in defect_fields
        )
        has_other_only = (not rec_ok) and (not has_in_scope_defect)

        if rec_ok:
            actual_ok_count += 1
            if pred_ok:
                true_ok_count += 1
            else:
                false_ng_count += 1
        else:
            actual_ng_count += 1
            if has_in_scope_defect:
                actual_ng_in_scope_count += 1
            elif has_other_only:
                actual_ng_other_only_count += 1

            if not pred_ok:
                true_ng_count += 1
                if has_in_scope_defect:
                    true_ng_in_scope_count += 1
            else:
                false_ok_count += 1

        # Track per-defect actual counts and missed defects (False Negatives)
        if not rec_ok:
            matched_cat = False
            for field, label in defect_fields:
                r_str = str(getattr(r.recorded, field, "0")).strip()
                p_str = str(getattr(r.predicted, field, "0")).strip()
                if r_str.startswith("1"):
                    matched_cat = True
                    counts[label]["actual"] += 1
                    if pred_ok or not p_str.startswith("1"):
                        counts[label]["missed"] += 1
                    if pred_ok:
                        missed_defects.append(
                            AccuracyPartAuditRow(
                                part_serial=r.part_serial,
                                customer_qr=r.customer_qr,
                                status=r.status,
                                inspection_state=r.inspection_state,
                                prescription_id=r.prescription_id,
                                machine_id=r.machine_id,
                                die_id=r.die_id,
                                manufactured_date=r.manufactured_date,
                                manufactured_time=r.manufactured_time,
                                defect_type=label,
                                predicted_label=f"OK (max {r.max_calibrated_prob_pct:.0f}%)",
                                recorded_label=f"{label} (1)",
                                outcome="MISSED",
                            )
                        )
            if not matched_cat and pred_ok:
                missed_defects.append(
                    AccuracyPartAuditRow(
                        part_serial=r.part_serial,
                        customer_qr=r.customer_qr,
                        status=r.status,
                        inspection_state=r.inspection_state,
                        prescription_id=r.prescription_id,
                        machine_id=r.machine_id,
                        die_id=r.die_id,
                        manufactured_date=r.manufactured_date,
                        manufactured_time=r.manufactured_time,
                        defect_type="Other (Out of Model Scope)",
                        predicted_label=f"OK (max {r.max_calibrated_prob_pct:.0f}%)",
                        recorded_label="Other (1)",
                        outcome="MISSED",
                    )
                )

        # Only consider this part for predicted defect gains/losses if the dual gate was passed (overall == DEFECT)
        if pred_ok:
            continue

        for field, label in defect_fields:
            p_val = getattr(r.predicted, field, "0")
            r_val = getattr(r.recorded, field, "0")

            p_str = str(p_val).strip()
            r_str = str(r_val).strip()

            # Count this defect type if it was individually flagged (prob > 60%)
            if p_str.startswith("1"):
                counts[label]["predicted"] += 1
                is_gain = r_str.startswith("1")
                if is_gain:
                    counts[label]["gains"] += 1
                    outcome = "GAIN"
                else:
                    counts[label]["losses"] += 1
                    outcome = "LOSS"

                audit_rows.append(
                    AccuracyPartAuditRow(
                        part_serial=r.part_serial,
                        customer_qr=r.customer_qr,
                        status=r.status,
                        inspection_state=r.inspection_state,
                        prescription_id=r.prescription_id,
                        machine_id=r.machine_id,
                        die_id=r.die_id,
                        manufactured_date=r.manufactured_date,
                        manufactured_time=r.manufactured_time,
                        defect_type=label,
                        predicted_label=p_str,
                        recorded_label=r_str,
                        outcome=outcome,
                    )
                )

    breakdown: List[DefectAccuracyItem] = []
    total_predicted = 0
    total_gains = 0
    total_losses = 0

    for _, label in defect_fields:
        c = counts[label]
        p_cnt = c["predicted"]
        g_cnt = c["gains"]
        l_cnt = c["losses"]
        a_cnt = c["actual"]
        m_cnt = c["missed"]
        acc = round((g_cnt / p_cnt) * 100, 1) if p_cnt > 0 else 0.0
        rec_pct = round(((a_cnt - m_cnt) / a_cnt) * 100, 1) if a_cnt > 0 else 0.0
        breakdown.append(
            DefectAccuracyItem(
                defect_type=label,
                predicted_count=p_cnt,
                gains=g_cnt,
                losses=l_cnt,
                actual_count=a_cnt,
                missed_count=m_cnt,
                recall_pct=rec_pct,
                accuracy_pct=acc,
            )
        )
        total_predicted += p_cnt
        total_gains += g_cnt
        total_losses += l_cnt

    overall_acc = (
        round(((true_ok_count + true_ng_count) / total_parts_evaluated) * 100, 1)
        if total_parts_evaluated > 0
        else (round((total_gains / total_predicted) * 100, 1) if total_predicted > 0 else 0.0)
    )

    ok_accuracy_pct = round((true_ok_count / actual_ok_count) * 100, 1) if actual_ok_count > 0 else 100.0
    ng_accuracy_pct = round((true_ng_count / actual_ng_count) * 100, 1) if actual_ng_count > 0 else 0.0
    balanced_accuracy_pct = (
        round((ok_accuracy_pct + ng_accuracy_pct) / 2.0, 1)
        if actual_ng_count > 0
        else ok_accuracy_pct
    )
    total_pred_ng = true_ng_count + false_ng_count
    part_precision_pct = round((true_ng_count / total_pred_ng) * 100, 1) if total_pred_ng > 0 else 0.0
    f1_score_pct = (
        round((2.0 * part_precision_pct * ng_accuracy_pct) / (part_precision_pct + ng_accuracy_pct), 1)
        if (part_precision_pct + ng_accuracy_pct) > 0
        else 0.0
    )
    ng_in_scope_recall_pct = (
        round((true_ng_in_scope_count / actual_ng_in_scope_count) * 100, 1)
        if actual_ng_in_scope_count > 0
        else 0.0
    )

    k_val = float(PREDICTION_CALIBRATION_K) if PREDICTION_CALIBRATION_ENABLED else None
    if total_parts_evaluated > 0 and total_pred_ng == 0 and actual_ng_count > 0:
        interp_note = (
            f"All {total_parts_evaluated:,} evaluated parts were predicted OK (0 flagged DEFECT). "
            f"Stored probabilities use Bayesian prior-shift k={k_val} (max exported={max_cal_pct:.1f}%, "
            f"implied raw model score={max_raw_pct:.1f}%), which sits below the >60% threshold. "
            f"Overall Accuracy ({overall_acc}%) equals the Recorded-OK share ({actual_ok_count:,}/{total_parts_evaluated:,}); "
            f"NG Recall is 0.0% ({actual_ng_in_scope_count:,} in-scope + {actual_ng_other_only_count:,} other-category defects)."
        )
    else:
        interp_note = (
            f"Evaluated {total_parts_evaluated:,} scanned parts with completed inspection "
            f"({actual_ok_count:,} OK, {actual_ng_count:,} NG: {actual_ng_in_scope_count:,} in 6-category model scope, "
            f"{actual_ng_other_only_count:,} other). Balanced Accuracy: {balanced_accuracy_pct}%."
        )

    return PredictionAccuracyReport(
        sample_size=total_predicted,
        total_gains=total_gains,
        total_losses=total_losses,
        overall_accuracy_pct=overall_acc,
        ok_accuracy_pct=ok_accuracy_pct,
        ng_accuracy_pct=ng_accuracy_pct,
        balanced_accuracy_pct=balanced_accuracy_pct,
        part_precision_pct=part_precision_pct,
        f1_score_pct=f1_score_pct,
        total_parts_evaluated=total_parts_evaluated,
        unscanned_count=unscanned_count,
        pending_inspection_count=pending_inspection_count,
        true_ok_count=true_ok_count,
        false_ng_count=false_ng_count,
        false_ok_count=false_ok_count,
        true_ng_count=true_ng_count,
        actual_ok_count=actual_ok_count,
        actual_ng_count=actual_ng_count,
        actual_ng_in_scope_count=actual_ng_in_scope_count,
        actual_ng_other_only_count=actual_ng_other_only_count,
        true_ng_in_scope_count=true_ng_in_scope_count,
        ng_in_scope_recall_pct=ng_in_scope_recall_pct,
        max_calibrated_prob_pct=max_cal_pct,
        max_implied_raw_prob_pct=max_raw_pct,
        calibration_k_used=k_val,
        threshold_pct=60.0,
        oor_gate=4,
        accuracy_interpretation_note=interp_note,
        breakdown=breakdown,
        audit_rows=audit_rows,
        missed_defects=missed_defects,
    )


def compute_hourly_mismatches(
    part_records: List[PartDefectComparisonRow],
) -> List[HourlyMismatchRow]:
    """
    Aggregate parameter deviations into hourly time-stamped buckets (IST).
    """
    buckets: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    for r in part_records:
        hour_str = r.manufactured_time[:2] if len(r.manufactured_time) >= 2 else "00"
        try:
            h_int = int(hour_str)
            hour_window = f"{h_int:02d}:00 - {(h_int + 1) % 24:02d}:00"
        except ValueError:
            hour_window = f"{hour_str}:00"

        key = (r.manufactured_date, hour_window, r.machine_id, r.die_id)
        if key not in buckets:
            buckets[key] = {
                "total_shots": 0,
                "mismatched_shots": 0,
                "recorded_defects": 0,
                "predicted_defects": 0,
            }

        b = buckets[key]
        b["total_shots"] += 1
        if (r.params_out_of_range or 0) >= 1:
            b["mismatched_shots"] += 1
        if str(r.recorded.ok).strip().upper() == "DEFECT":
            b["recorded_defects"] += 1
        if str(r.predicted.ok).strip().upper() == "DEFECT":
            b["predicted_defects"] += 1

    results: List[HourlyMismatchRow] = []
    for (mfg_date, h_win, m_id, d_id), stats in sorted(
        buckets.items(), key=lambda x: (x[0][0], x[0][1]), reverse=True
    ):
        tot = stats["total_shots"]
        mismatch = stats["mismatched_shots"]
        rate = round((mismatch / tot) * 100, 1) if tot > 0 else 0.0

        top_dev_str = (
            f"{mismatch} shots with ≥1 parameter deviation" if mismatch > 0 else "All parameters within range"
        )

        results.append(
            HourlyMismatchRow(
                date=mfg_date,
                hour_window=h_win,
                machine_id=m_id,
                die_id=d_id,
                total_shots=tot,
                mismatched_shots=mismatch,
                mismatch_rate_pct=rate,
                recorded_defects=stats["recorded_defects"],
                predicted_defects=stats["predicted_defects"],
                top_deviations=top_dev_str,
            )
        )
    return results


def fetch_hourly_recipe_mismatches(
    client: Optional[str] = "All",
    machine: Optional[str] = "All",
    die: Optional[str] = "All",
    period: str = "all",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[HourlyRecipeMismatchRow]:
    """
    Fetch and aggregate hourly recipe setting deviations:
    Compares Machine Setpoint Parameters (operating_parameter.recomended_*) against
    the part's linked AI Prescription (p.id_calibration_used, falling back to latest
    calibration for that die/machine).

    Key accuracy & reconciliation guarantees:
      - Reconciles ALL shots in the period (total_shots vs setpoint_covered_shots vs missing_setpoint_shots).
      - Distinguishes unavailable/unconfigured PLC limits (NULL or sentinel 0.00 where PLC
        never configures a limit) from genuine operator setpoint deviations (>=15% delta).
      - Maps parameter aliases cleanly across all dies (including S16).
    """
    conn = _get_db_conn()
    if not conn:
        logger.warning("Database connection unavailable for fetch_hourly_recipe_mismatches")
        return []

    try:
        where_clauses = ["p.id_part IS NOT NULL", "p.manufactored_on IS NOT NULL"]
        params: List[Any] = []

        if die and die != "All":
            where_clauses.append("p.id_die = %s")
            params.append(die)
        if machine and machine != "All":
            where_clauses.append("(p.id_machine::text = %s OR m.name = %s)")
            params.extend([machine, machine])
        if client and client != "All":
            where_clauses.append("c.name = %s")
            params.append(client)

        period_start, period_end = _production_day_bounds(period, start_date, end_date)
        if period_start is not None:
            where_clauses.append("p.manufactored_on >= %s")
            params.append(period_start)
        if period_end is not None:
            where_clauses.append("p.manufactored_on < %s")
            params.append(period_end)

        where_sql = " AND ".join(where_clauses)

        # 1. Reconciled hourly shot totals & setpoint coverage (all parts, including those without PLC setpoints)
        coverage_query = f"""
            SELECT
                TO_CHAR(p.manufactored_on AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD') AS mfg_date,
                EXTRACT(HOUR FROM p.manufactored_on AT TIME ZONE 'Asia/Kolkata')::int AS mfg_hour,
                COALESCE(m.name, p.id_machine::text, 'UBE 850T-2') AS machine_name,
                COALESCE(p.id_die, 'Unknown') AS die_id,
                COUNT(DISTINCT p.id_part) AS total_shots,
                COUNT(DISTINCT CASE
                    WHEN op.recomended_baseline IS NOT NULL
                      OR op.recomended_lower_tolerance IS NOT NULL
                      OR op.recomended_upper_tolerance IS NOT NULL
                    THEN p.id_part
                END) AS setpoint_covered_shots
            FROM rico.part p
            LEFT JOIN rico.machine m ON p.id_machine::text = m.id_machine::text
            LEFT JOIN rico.client c ON p.id_client = c.id_client
            LEFT JOIN rico.operating_parameter op ON op.id_part = p.id_part
            WHERE {where_sql}
            GROUP BY mfg_date, mfg_hour, machine_name, p.id_die
            ORDER BY mfg_date DESC, mfg_hour DESC;
        """

        # 2. Parameter-level setpoint statistics per hour and calibration ID
        param_query = f"""
            SELECT
                TO_CHAR(p.manufactored_on AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD') AS mfg_date,
                EXTRACT(HOUR FROM p.manufactored_on AT TIME ZONE 'Asia/Kolkata')::int AS mfg_hour,
                COALESCE(m.name, p.id_machine::text, 'UBE 850T-2') AS machine_name,
                COALESCE(p.id_die, 'Unknown') AS die_id,
                p.id_calibration_used,
                op.parameter_name,
                AVG(op.recomended_lower_tolerance) AS avg_set_lower,
                MIN(op.recomended_lower_tolerance) AS min_set_lower,
                MAX(op.recomended_lower_tolerance) AS max_set_lower,
                AVG(op.recomended_upper_tolerance) AS avg_set_upper,
                MIN(op.recomended_upper_tolerance) AS min_set_upper,
                MAX(op.recomended_upper_tolerance) AS max_set_upper
            FROM rico.part p
            LEFT JOIN rico.machine m ON p.id_machine::text = m.id_machine::text
            LEFT JOIN rico.client c ON p.id_client = c.id_client
            JOIN rico.operating_parameter op ON op.id_part = p.id_part
            WHERE {where_sql}
              AND (
                  op.recomended_baseline IS NOT NULL
                  OR op.recomended_lower_tolerance IS NOT NULL
                  OR op.recomended_upper_tolerance IS NOT NULL
              )
            GROUP BY mfg_date, mfg_hour, machine_name, p.id_die, p.id_calibration_used, op.parameter_name
            ORDER BY mfg_date DESC, mfg_hour DESC;
        """

        # 3. Calibration parameter lookup (by id_calibration AND fallback latest per die/machine)
        calib_query = """
            SELECT
                dc.id_calibration,
                dc.id_die,
                COALESCE(m.name, dc.id_machine::text, 'UBE 850T-2') AS machine_name,
                cp.parameter_name,
                cp.baseline,
                cp.lower_tolerance,
                cp.upper_tolerance
            FROM rico.die_calibration dc
            LEFT JOIN rico.machine m ON dc.id_machine::text = m.id_machine::text
            JOIN rico.calibration_parameter cp ON cp.id_calibration = dc.id_calibration
            ORDER BY dc.id_calibration DESC;
        """

        with conn.cursor() as cur:
            cur.execute(coverage_query, tuple(params))
            coverage_rows = cur.fetchall()
            if not coverage_rows:
                return []

            cur.execute(param_query, tuple(params))
            param_rows = cur.fetchall()

            cur.execute(calib_query)
            calib_rows = cur.fetchall()

        calib_by_id: Dict[Tuple[int, str], Tuple[Optional[float], Optional[float], Optional[float]]] = {}
        latest_calib_dm: Dict[Tuple[str, str, str], Tuple[Optional[float], Optional[float], Optional[float]]] = {}
        latest_calib_d: Dict[Tuple[str, str], Tuple[Optional[float], Optional[float], Optional[float]]] = {}

        for c_id, c_die, c_mach, c_pname, c_base, c_low, c_high in calib_rows:
            clean_cp = (c_pname or "").strip().lower()
            disp = _ALIAS_TO_DISPLAY.get(clean_cp) or _ALIAS_TO_DISPLAY.get(clean_cp.replace(" ", "_")) or str(c_pname or "")
            vals = (
                float(c_base) if c_base is not None else None,
                float(c_low) if c_low is not None else None,
                float(c_high) if c_high is not None else None,
            )
            calib_by_id.setdefault((int(c_id), disp), vals)
            latest_calib_dm.setdefault((str(c_die), str(c_mach), disp), vals)
            latest_calib_d.setdefault((str(c_die), disp), vals)

        # Detect which parameters never receive non-zero PLC limits across the queried window (sentinel 0.00)
        global_lower_bounds: Dict[Tuple[str, str], List[float]] = {}
        global_upper_bounds: Dict[Tuple[str, str], List[float]] = {}
        for pr in param_rows:
            die_id = str(pr[3] or "Unknown")
            raw_pname = str(pr[5] or "").strip()
            disp_name = (
                _ALIAS_TO_DISPLAY.get(raw_pname.lower())
                or _ALIAS_TO_DISPLAY.get(raw_pname.lower().replace(" ", "_"))
                or raw_pname
            )
            if pr[7] is not None and pr[8] is not None:
                global_lower_bounds.setdefault((die_id, disp_name), []).extend([float(pr[7]), float(pr[8])])
            if pr[10] is not None and pr[11] is not None:
                global_upper_bounds.setdefault((die_id, disp_name), []).extend([float(pr[10]), float(pr[11])])

        always_zero_lower = {
            k for k, vals in global_lower_bounds.items() if vals and min(vals) == 0.0 and max(vals) == 0.0
        }
        always_zero_upper = {
            k for k, vals in global_upper_bounds.items() if vals and min(vals) == 0.0 and max(vals) == 0.0
        }

        hourly_buckets: Dict[Tuple[str, int, str, str], Dict[str, Any]] = {}
        for mfg_date, mfg_hour, mach_id, die_id, tot_shots, covered_shots in coverage_rows:
            key = (str(mfg_date), int(mfg_hour or 0), str(mach_id), str(die_id))
            tot = int(tot_shots or 0)
            cov = int(covered_shots or 0)
            hourly_buckets[key] = {
                "total_shots": tot,
                "setpoint_covered_shots": cov,
                "missing_setpoint_shots": max(0, tot - cov),
                "lower_deviations": [],
                "upper_deviations": [],
                "deviations": [],
                "unavailable_params": set(),
            }

        for r in param_rows:
            mfg_date = str(r[0])
            mfg_hour = int(r[1]) if r[1] is not None else 0
            mach_id = str(r[2] or "UBE 850T-2")
            die_id = str(r[3] or "Unknown")
            calib_used = r[4]
            raw_pname = str(r[5] or "").strip()
            disp_name = (
                _ALIAS_TO_DISPLAY.get(raw_pname.lower())
                or _ALIAS_TO_DISPLAY.get(raw_pname.lower().replace(" ", "_"))
                or raw_pname
            )

            set_l = float(r[6]) if r[6] is not None else None
            set_u = float(r[9]) if r[9] is not None else None

            cal_vals = None
            if calib_used is not None:
                cal_vals = calib_by_id.get((int(calib_used), disp_name))
            if cal_vals is None:
                cal_vals = latest_calib_dm.get((die_id, mach_id, disp_name)) or latest_calib_d.get((die_id, disp_name))
            sug_l = cal_vals[1] if cal_vals else None
            sug_u = cal_vals[2] if cal_vals else None

            key = (mfg_date, mfg_hour, mach_id, die_id)
            bucket = hourly_buckets.get(key)
            if bucket is None:
                continue

            both_zero_sentinel = (set_l == 0.0 and set_u == 0.0) and ((sug_l or 0.0) != 0.0 or (sug_u or 0.0) != 0.0)

            # Lower limit comparison
            if set_l is None or both_zero_sentinel or ((die_id, disp_name) in always_zero_lower and (sug_l or 0.0) != 0.0):
                if sug_l is not None and sug_l != 0.0:
                    bucket["unavailable_params"].add(f"{disp_name} (Lower)")
            elif sug_l is not None:
                diff_pct_l = ((set_l - sug_l) / abs(sug_l) * 100.0) if sug_l != 0 else (100.0 if set_l != 0 else 0.0)
                if abs(diff_pct_l) >= 15.0:
                    l_txt = f"{disp_name}: Set {set_l:.2f} vs Sug {sug_l:.2f} ({diff_pct_l:+.1f}%)"
                    if l_txt not in bucket["lower_deviations"]:
                        bucket["lower_deviations"].append(l_txt)
                        bucket["deviations"].append(f"Lower {l_txt}")

            # Upper limit comparison
            if set_u is None or both_zero_sentinel or ((die_id, disp_name) in always_zero_upper and (sug_u or 0.0) != 0.0):
                if sug_u is not None and sug_u != 0.0:
                    bucket["unavailable_params"].add(f"{disp_name} (Upper)")
            elif sug_u is not None:
                diff_pct_u = ((set_u - sug_u) / abs(sug_u) * 100.0) if sug_u != 0 else (100.0 if set_u != 0 else 0.0)
                if abs(diff_pct_u) >= 15.0:
                    u_txt = f"{disp_name}: Set {set_u:.2f} vs Sug {sug_u:.2f} ({diff_pct_u:+.1f}%)"
                    if u_txt not in bucket["upper_deviations"]:
                        bucket["upper_deviations"].append(u_txt)
                        bucket["deviations"].append(f"Upper {u_txt}")

        res: List[HourlyRecipeMismatchRow] = []
        for (m_date, m_hour, m_mach, m_die), data in sorted(
            hourly_buckets.items(), key=lambda x: (x[0][0], x[0][1]), reverse=True
        ):
            h_win = f"{m_hour:02d}:00 - {(m_hour + 1) % 24:02d}:00"
            l_devs = data["lower_deviations"]
            u_devs = data["upper_deviations"]
            all_devs = data["deviations"]
            unavail_list = sorted(data["unavailable_params"])
            unique_param_names = set(
                [x.split(":")[0].strip() for x in l_devs] +
                [x.split(":")[0].strip() for x in u_devs]
            )
            dev_count = len(unique_param_names)
            tot = data["total_shots"]
            cov = data["setpoint_covered_shots"]
            miss_cov = data["missing_setpoint_shots"]
            mismatched_shots = cov if dev_count > 0 else 0
            rate = round((mismatched_shots / cov) * 100.0, 1) if (dev_count > 0 and cov > 0) else 0.0
            if cov == 0:
                status_label = "NO SETPOINTS"
            elif dev_count > 0:
                status_label = "MISMATCH DETECTED"
            else:
                status_label = "COMPLIANT"

            res.append(
                HourlyRecipeMismatchRow(
                    date=m_date,
                    hour_window=h_win,
                    machine_id=m_mach,
                    die_id=m_die,
                    total_shots=tot,
                    setpoint_covered_shots=cov,
                    missing_setpoint_shots=miss_cov,
                    mismatched_shots=mismatched_shots,
                    mismatch_rate_pct=rate,
                    deviated_parameters_count=dev_count,
                    unavailable_parameters_count=len(unavail_list),
                    lower_mismatches=l_devs,
                    upper_mismatches=u_devs,
                    deviated_parameters=all_devs,
                    unavailable_parameters=unavail_list,
                    status=status_label,
                )
            )

        return res

    except Exception as exc:
        logger.exception("fetch_hourly_recipe_mismatches query failed: %s", exc)
        return []
    finally:
        conn.close()


def lookup_part_dossier(query_str: str) -> Dict[str, Any]:
    """
    Direct global lookup of a part by Part ID or Customer QR across the entire database.
    Returns complete prediction results, plant inspection rejections, and all 23 parameters.
    """
    clean_q = (query_str or "").strip()
    if not clean_q:
        return {"found": False, "message": "Search query cannot be empty"}

    conn = _get_db_conn()
    if not conn:
        return {"found": False, "message": "Database offline or unavailable"}

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 
                    p.id_part,
                    p.id_die,
                    COALESCE(m.name, p.id_machine::text, 'UBE 850T-2') as machine_name,
                    p.manufactored_on,
                    p.customer_qr,
                    p.id_calibration_used,
                    p.status,
                    p.shot_number,
                    p.production_date
                FROM rico.part p
                LEFT JOIN rico.machine m ON p.id_machine::text = m.id_machine::text
                WHERE p.id_part = %s OR p.customer_qr = %s OR p.id_part ILIKE %s
                ORDER BY p.manufactored_on DESC
                LIMIT 1;
                """,
                (clean_q, clean_q, f"%{clean_q}%"),
            )
            part_row = cur.fetchone()
            if not part_row:
                return {
                    "found": False,
                    "query": clean_q,
                    "message": f"Part '{clean_q}' not found in database.",
                }

            pid, die_id, m_name, mfg_on, cust_qr, calib_id, p_status, shot_no, prod_date = part_row
            mfg_on_ist = _to_ist(mfg_on)
            mfg_date = mfg_on_ist.strftime("%Y-%m-%d") if hasattr(mfg_on_ist, "strftime") else str(mfg_on)[:10]
            mfg_time = mfg_on_ist.strftime("%H:%M:%S") if hasattr(mfg_on_ist, "strftime") else "00:00:00"

            # 1. Actual recorded defects from rico.part_quality
            cur.execute(
                "SELECT defect_type FROM rico.part_quality WHERE enabled IS TRUE AND id_part = %s;",
                (pid,),
            )
            actual_defects = [str(r[0]) for r in cur.fetchall() if r[0]]
            has_actual_defect = len(actual_defects) > 0

            # 2. Predicted defects from rico.part_quality_prediction
            cur.execute(
                """
                SELECT defect_type, defect_probability, monitor_verdict, params_out_of_range, params_compared
                FROM rico.part_quality_prediction
                WHERE id_part = %s;
                """,
                (pid,),
            )
            pqp_rows = cur.fetchall()
            pred_map = {}
            part_mv = "PASS"
            part_oor = 0
            part_comp = 23
            for dtype, prob, mv, oor, comp in pqp_rows:
                if dtype:
                    pred_map[str(dtype).lower()] = float(prob) if prob is not None else 0.0
                if mv:
                    part_mv = str(mv).upper()
                if oor is not None:
                    part_oor = int(oor)
                if comp is not None:
                    part_comp = int(comp)

            DEFECT_PROB_THRESHOLD = 0.60
            any_high_prob = any(p > DEFECT_PROB_THRESHOLD for p in pred_map.values())
            is_pred_defect = any_high_prob and (part_oor >= 4)
            max_cal_prob = max((float(v) for v in pred_map.values()), default=0.0)
            max_cal_pct = round(max_cal_prob * 100.0, 1)
            max_raw_pct = round(_invert_calibrated_prob(max_cal_prob) * 100.0, 1) if max_cal_prob > 0 else 0.0
            norm_status, inspection_state = _classify_inspection_state(
                p_status, has_actual_defect, mfg_on_ist
            )

            # 3. All 23 Operating Parameters
            params_dict = {}
            try:
                cur.execute(
                    "SELECT * FROM rico.vw_part_operating_parameters_wide WHERE id_part = %s LIMIT 1;",
                    (pid,),
                )
                if cur.description:
                    c_names = [d[0].lower() for d in cur.description]
                    wide_row = cur.fetchone()
                    if wide_row:
                        r_dict = dict(zip(c_names, wide_row))
                        for p_name, aliases in REPORT_PARAMETERS:
                            for a in aliases:
                                key_a = a.lower().replace(" ", "_")
                                if key_a in r_dict and r_dict[key_a] is not None:
                                    try:
                                        params_dict[p_name] = round(float(r_dict[key_a]), 2)
                                    except Exception:
                                        params_dict[p_name] = r_dict[key_a]
                                    break
            except Exception:
                if hasattr(conn, "rollback"):
                    conn.rollback()

            if not params_dict:
                cur.execute(
                    "SELECT parameter_name, value FROM rico.operating_parameter WHERE id_part = %s;",
                    (pid,),
                )
                alias_map = {}
                for p_name, aliases in REPORT_PARAMETERS:
                    for a in aliases:
                        alias_map[a.lower()] = p_name
                        alias_map[a.lower().replace(" ", "_")] = p_name
                for pname, val in cur.fetchall():
                    cp = (pname or "").lower().strip()
                    disp = alias_map.get(cp) or alias_map.get(cp.replace(" ", "_"))
                    if disp and val is not None:
                        try:
                            params_dict[disp] = round(float(val), 2)
                        except Exception:
                            params_dict[disp] = val

            return {
                "found": True,
                "part_info": {
                    "id_part": str(pid),
                    "customer_qr": str(cust_qr or "-"),
                    "die_id": str(die_id),
                    "machine_id": str(m_name),
                    "manufactured_date": mfg_date,
                    "manufactured_time": mfg_time,
                    "prescription_id": str(calib_id or "-"),
                    "status": norm_status,
                    "inspection_state": inspection_state,
                    "shot_number": shot_no,
                },
                "prediction": {
                    "verdict": "DEFECT" if is_pred_defect else "OK",
                    "monitor_verdict": part_mv,
                    "params_out_of_range": part_oor,
                    "params_compared": part_comp,
                    "max_calibrated_prob_pct": max_cal_pct,
                    "max_implied_raw_prob_pct": max_raw_pct,
                    "defects": {
                        "blow_hole": f"{int(pred_map.get('blow_hole', 0.0) * 100)}%",
                        "non_filling": f"{int(pred_map.get('non_filling', 0.0) * 100)}%",
                        "porosity": f"{int(pred_map.get('porosity', 0.0) * 100)}%",
                        "shrinkage": f"{int(pred_map.get('shrinkage', 0.0) * 100)}%",
                        "chip_off": f"{int(pred_map.get('chipoff', pred_map.get('chip_off', 0.0)) * 100)}%",
                        "crack": f"{int(pred_map.get('crack', 0.0) * 100)}%",
                    },
                },
                "plant_inspection": {
                    "verdict": "DEFECT" if has_actual_defect else norm_status,
                    "inspection_state": inspection_state,
                    "defects": actual_defects or (["OK (Passed)"] if norm_status == "OK" else []),
                },
                "parameters": params_dict,
                "parameter_units": REPORT_PARAMETER_UNITS,
            }
    finally:
        conn.close()


def get_report_preview_data(
    client: Optional[str] = "All",
    machine: Optional[str] = "All",
    die: Optional[str] = "All",
    period: str = "last_month",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    search: Optional[str] = None,
    recorded_status: str = "ALL",
    predicted_status: str = "ALL",
    defect_category: str = "ALL",
    page: int = 1,
    page_size: int = REPORT_DEFAULT_PAGE_SIZE,
    include_full_history: bool = False,
) -> ReportPreviewResponse:
    """
    Get compiled JSON preview data for frontend UI viewing.
    Applies search, recorded_status, predicted_status, and defect_category filters
    across the COMPLETE selected period before paginating, and returns reconciled
    full-period filter counts.
    """
    available_months = fetch_available_report_months()
    prescribed = fetch_prescribed_parameters(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
        include_full_history=include_full_history,
    )

    is_valid, period_err = validate_report_period(period, start_date, end_date, for_export=False)
    if not is_valid:
        return ReportPreviewResponse(
            prescribed_parameters=prescribed,
            part_defect_records=[],
            prediction_accuracy=compute_prediction_accuracy([]),
            hourly_mismatches=[],
            hourly_recipe_mismatches=[],
            summary=ReportSummary(
                total_prescriptions=len(prescribed),
                total_parts=0,
                die=die or "All",
                machine=machine or "All",
                period=period or "last_month",
                matching_parts=0,
                filtered_total=0,
                page=1,
                page_size=page_size,
                total_pages=1,
                preview_truncated=False,
                too_large=True,
                size_warning=period_err,
                available_months=available_months,
                parameter_units=REPORT_PARAMETER_UNITS,
            ),
        )

    matching_parts = count_report_matching_parts(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    if matching_parts > REPORT_MAX_EXPORT_ROWS:
        return ReportPreviewResponse(
            prescribed_parameters=prescribed,
            part_defect_records=[],
            prediction_accuracy=compute_prediction_accuracy([]),
            hourly_mismatches=[],
            hourly_recipe_mismatches=[],
            summary=ReportSummary(
                total_prescriptions=len(prescribed),
                total_parts=0,
                die=die or "All",
                machine=machine or "All",
                period=period or "last_month",
                matching_parts=matching_parts,
                filtered_total=0,
                page=1,
                page_size=page_size,
                total_pages=1,
                preview_truncated=False,
                too_large=True,
                size_warning=(
                    f"Selection contains {matching_parts:,} parts, which exceeds the {REPORT_MAX_EXPORT_ROWS:,}-part "
                    "browser preview limit. Please filter by Die/Machine or use Complete History Export (.csv / .xlsx)."
                ),
                available_months=available_months,
                parameter_units=REPORT_PARAMETER_UNITS,
            ),
        )

    # Fetch month-level defect records WITHOUT heavy 23-col operating parameter pivot for crisp preview speed
    defect_records_all = fetch_part_defect_comparisons(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=None,
        include_parameters=False,
    )
    filter_counts = compute_report_filter_counts(defect_records_all)
    accuracy = compute_prediction_accuracy(defect_records_all)
    hourly = compute_hourly_mismatches(defect_records_all)
    recipe_hourly = fetch_hourly_recipe_mismatches(
        client=client,
        machine=machine,
        die=die,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=None,
    )

    filtered_records = filter_part_defect_records(
        defect_records_all,
        search=search,
        recorded_status=recorded_status,
        predicted_status=predicted_status,
        defect_category=defect_category,
    )
    filtered_total = len(filtered_records)

    safe_page_size = min(max(int(limit or page_size or REPORT_DEFAULT_PAGE_SIZE), 1), REPORT_UI_PREVIEW_LIMIT)
    total_pages = max(1, (filtered_total + safe_page_size - 1) // safe_page_size)
    safe_page = min(max(int(page or 1), 1), total_pages)
    start_idx = (safe_page - 1) * safe_page_size
    end_idx = start_idx + safe_page_size
    preview_records = filtered_records[start_idx:end_idx]

    total_matched = max(matching_parts, len(defect_records_all))
    preview_truncated = filtered_total > len(preview_records)
    trunc_warning = (
        f"Showing page {safe_page} of {total_pages} ({len(preview_records):,} of {filtered_total:,} matching parts across all {total_matched:,} parts in this period). "
        f"Search and filters apply to the complete selected period; use Lookup DB for cross-period global lookup or Export for full downloads."
        if preview_truncated
        else None
    )

    return ReportPreviewResponse(
        prescribed_parameters=prescribed,
        part_defect_records=preview_records,
        prediction_accuracy=accuracy,
        hourly_mismatches=hourly,
        hourly_recipe_mismatches=recipe_hourly,
        summary=ReportSummary(
            total_prescriptions=len(prescribed),
            total_parts=len(defect_records_all),
            die=die or "All",
            machine=machine or "All",
            period=period or "last_month",
            matching_parts=total_matched,
            filtered_total=filtered_total,
            page=safe_page,
            page_size=safe_page_size,
            total_pages=total_pages,
            preview_truncated=preview_truncated,
            too_large=False,
            size_warning=trunc_warning,
            available_months=available_months,
            filter_counts=filter_counts,
            parameter_units=REPORT_PARAMETER_UNITS,
        ),
    )


def _sheet1_headers_with_units() -> List[str]:
    headers = [
        "Machine ID",
        "Die ID",
        "Prescription ID",
        "Date Provided",
        "Effective From (IST)",
        "Effective To (IST)",
        "Status",
        "Parts Linked (Period)",
    ]
    for p_name, _ in REPORT_PARAMETERS:
        unit = REPORT_PARAMETER_UNITS.get(p_name, "")
        label = f"{p_name} ({unit})" if unit else p_name
        headers.extend([f"{label} - Min", f"{label} - Mean", f"{label} - Max"])
    return headers


def _sheet1_row_values(r: PrescribedParameterRow) -> List[Any]:
    row_values: List[Any] = [
        r.machine_id,
        r.die_id,
        r.prescription_id,
        r.date_provided,
        r.effective_from or r.date_provided,
        r.effective_to or "Current (Active)",
        "Active" if r.is_active else "Superseded",
        r.parts_linked_count,
    ]
    for p_name, _ in REPORT_PARAMETERS:
        p_val = r.parameters.get(p_name, ParameterMinMeanMax())
        row_values.extend([p_val.min, p_val.mean, p_val.max])
    return row_values


def _sheet2_headers_with_units() -> List[str]:
    return [
        "Source",
        "Today's Date",
        "Machine ID",
        "Die ID",
        "Manufactured Date",
        "Manufactured Time",
        "Part Serial",
        "Customer QR",
        "Status",
        "Inspection State",
        "Prescription ID",
        # Parameter Health (OOR)
        "Monitor Verdict",
        "OOR / Compared",
        "OOR Status (≥4 Rule)",
        # Predicted
        "OK",
        "Max Prob (Cal / Raw %)",
        "Blow Hole",
        "Non-filling",
        "Porosity",
        "Shrinkage",
        "Chip-off",
        "Crack",
        # Recorded
        "OK",
        "Blow Hole",
        "Non-filling",
        "Porosity",
        "Shrinkage",
        "Chip-off",
        "Crack",
        "Other",
        # Actual 23 Operating Parameters with units
        *[
            f"{p_name} ({REPORT_PARAMETER_UNITS[p_name]})"
            if REPORT_PARAMETER_UNITS.get(p_name)
            else p_name
            for p_name, _ in REPORT_PARAMETERS
        ],
    ]


def _sheet2_row_values(b: PartDefectComparisonRow) -> List[Any]:
    is_part_scanned = str(b.predicted.ok).strip().upper() != "NOT SCANNED" and (
        (b.params_compared or 0) > 0 or bool(b.monitor_verdict)
    )
    if not is_part_scanned:
        oor_status_str = "NOT SCANNED (Missing Telemetry)"
        oor_compared_str = "Not Scanned"
        monitor_str = "NOT SCANNED"
        max_prob_str = "—"
    else:
        oor_status_str = (
            f"≥4 OOR ({b.params_out_of_range} out of range)"
            if (b.params_out_of_range or 0) >= 4
            else f"<4 OOR ({b.params_out_of_range} out of range)"
        )
        oor_compared_str = (
            f"{b.params_out_of_range} / {b.params_compared}"
            if b.params_compared
            else str(b.params_out_of_range)
        )
        monitor_str = b.monitor_verdict or "-"
        max_prob_str = (
            f"{b.max_calibrated_prob_pct:.1f}% (raw {b.max_implied_raw_prob_pct:.1f}%)"
            if b.max_calibrated_prob_pct > 0
            else "0.0%"
        )

    return [
        b.source,
        b.today_date,
        b.machine_id,
        b.die_id,
        b.manufactured_date,
        b.manufactured_time,
        b.part_serial,
        b.customer_qr,
        b.status or "-",
        b.inspection_state or "-",
        b.prescription_id,
        monitor_str,
        oor_compared_str,
        oor_status_str,
        b.predicted.ok,
        max_prob_str,
        b.predicted.blow_hole,
        b.predicted.non_filling,
        b.predicted.porosity,
        b.predicted.shrinkage,
        b.predicted.chip_off,
        b.predicted.crack,
        b.recorded.ok,
        b.recorded.blow_hole,
        b.recorded.non_filling,
        b.recorded.porosity,
        b.recorded.shrinkage,
        b.recorded.chip_off,
        b.recorded.crack,
        b.recorded.other,
        *[b.parameters.get(p_name, "-") for p_name, _ in REPORT_PARAMETERS],
    ]


def generate_report_csv_stream(
    client: Optional[str] = "All",
    machine: Optional[str] = "All",
    die: Optional[str] = "All",
    period: str = "last_month",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    recorded_status: str = "ALL",
    predicted_status: str = "ALL",
    defect_category: str = "ALL",
    search: Optional[str] = None,
) -> Iterator[bytes]:
    """
    Stream complete part-wise predictions, recorded outcomes, and all 23 operating
    parameters (with units) as UTF-8 CSV without any 31-day limit.
    """
    is_valid, period_err = validate_report_period(period, start_date, end_date, for_export=True)
    if not is_valid:
        raise ValueError(period_err or "Invalid report period.")

    rows = fetch_part_defect_comparisons(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        include_parameters=True,
    )
    filtered = filter_part_defect_records(
        rows,
        search=search,
        recorded_status=recorded_status,
        predicted_status=predicted_status,
        defect_category=defect_category,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_sheet2_headers_with_units())
    yield buf.getvalue().encode("utf-8-sig")
    buf.seek(0)
    buf.truncate(0)

    for idx, b in enumerate(filtered, 1):
        writer.writerow(_sheet2_row_values(b))
        if idx % 500 == 0:
            yield buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate(0)

    rem = buf.getvalue()
    if rem:
        yield rem.encode("utf-8")


def generate_report_excel_workbook(
    client: Optional[str] = "All",
    machine: Optional[str] = "All",
    die: Optional[str] = "All",
    period: str = "last_month",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
    include_full_history: bool = True,
    recorded_status: str = "ALL",
    predicted_status: str = "ALL",
    defect_category: str = "ALL",
    search: Optional[str] = None,
) -> io.BytesIO:
    """
    Generate the 4-sheet Excel workbook:
      1. Prescription history (die/machine versions, effective dates, units, linked counts)
      2. Predicted vs Actual (with inspection state, max cal/raw prob, and all 23 parameters with units)
      3. Prediction Accuracy (confusion matrix, recall/precision/balanced accuracy, scope split, missed defects)
      4. Hourly Mismatches (reconciled total vs setpoint-covered shots, unavailable vs genuine deviations)
    Supports complete multi-month / All-Time exports using write_only mode for large datasets.
    """
    is_valid, period_err = validate_report_period(period, start_date, end_date, for_export=True)
    if not is_valid:
        raise ValueError(period_err or "Invalid report period.")

    matching_parts = count_report_matching_parts(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    max_xlsx_rows = 250000
    if limit is None and matching_parts > max_xlsx_rows:
        raise ValueError(
            f"Selection contains {matching_parts:,} parts, exceeding the {max_xlsx_rows:,}-row XLSX limit. "
            "Use format=csv for unlimited streaming export or narrow the date range."
        )

    prescribed_rows = fetch_prescribed_parameters(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
        include_full_history=include_full_history,
    )
    defect_comparison_rows_all = fetch_part_defect_comparisons(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        include_parameters=True,
    )
    defect_comparison_rows = filter_part_defect_records(
        defect_comparison_rows_all,
        search=search,
        recorded_status=recorded_status,
        predicted_status=predicted_status,
        defect_category=defect_category,
    )

    accuracy_report = compute_prediction_accuracy(defect_comparison_rows)
    filter_counts = compute_report_filter_counts(defect_comparison_rows)
    recipe_hourly_rows = fetch_hourly_recipe_mismatches(
        client=client,
        machine=machine,
        die=die,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    hourly_rows = compute_hourly_mismatches(defect_comparison_rows)

    use_write_only = len(defect_comparison_rows) > REPORT_XLSX_STREAM_THRESHOLD
    wb = openpyxl.Workbook(write_only=use_write_only)

    # Reusable Styles
    font_family = "Segoe UI"
    thin_border = Border(
        left=Side(style="thin", color="D9D9D9"),
        right=Side(style="thin", color="D9D9D9"),
        top=Side(style="thin", color="D9D9D9"),
        bottom=Side(style="thin", color="D9D9D9"),
    )
    header_border = Border(
        left=Side(style="thin", color="B0B0B0"),
        right=Side(style="thin", color="B0B0B0"),
        top=Side(style="thin", color="B0B0B0"),
        bottom=Side(style="thin", color="B0B0B0"),
    )

    fill_id_header = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
    fill_presc_header = PatternFill(start_color="2E75B6", end_color="2E75B6", fill_type="solid")
    fill_oor_header = PatternFill(start_color="B25900", end_color="B25900", fill_type="solid")
    fill_pred_header = PatternFill(start_color="7030A0", end_color="7030A0", fill_type="solid")
    fill_rec_header = PatternFill(start_color="C65911", end_color="C65911", fill_type="solid")
    fill_param_header = PatternFill(start_color="117A65", end_color="117A65", fill_type="solid")
    fill_zebra = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
    fill_gain = PatternFill(start_color="E2F0D9", end_color="E2F0D9", fill_type="solid")
    fill_loss = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
    fill_metric_kpi = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    fill_recipe_header = PatternFill(start_color="4A235A", end_color="4A235A", fill_type="solid")
    fill_recipe_sub = PatternFill(start_color="2C1838", end_color="2C1838", fill_type="solid")
    fill_compliant = PatternFill(start_color="E2F0D9", end_color="E2F0D9", fill_type="solid")
    fill_deviation = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")

    font_top_header = Font(name=font_family, size=11, bold=True, color="FFFFFF")
    font_sub_header = Font(name=font_family, size=9, bold=True, color="FFFFFF")
    font_data = Font(name=font_family, size=9)
    font_data_bold = Font(name=font_family, size=9, bold=True)
    font_gain = Font(name=font_family, size=9, bold=True, color="385723")
    font_loss = Font(name=font_family, size=9, bold=True, color="C65911")
    font_kpi_val = Font(name=font_family, size=11, bold=True, color="1F4E79")
    align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    align_left = Alignment(horizontal="left", vertical="center")

    s1_headers = _sheet1_headers_with_units()
    s2_headers = _sheet2_headers_with_units()

    if use_write_only:
        # Streaming write_only mode for large multi-month exports (>10,000 rows)
        def _wo_header_row(ws, texts: List[str], fill_fn) -> None:
            cells = []
            for idx, txt in enumerate(texts, 1):
                c = WriteOnlyCell(ws, value=txt)
                c.font = font_sub_header
                c.fill = fill_fn(idx)
                c.alignment = align_center
                c.border = header_border
                cells.append(c)
            ws.append(cells)

        ws1 = wb.create_sheet(title="Prescription history")
        _wo_header_row(ws1, s1_headers, lambda idx: fill_id_header if idx <= 8 else fill_presc_header)
        for r in prescribed_rows:
            ws1.append(_sheet1_row_values(r))

        ws2 = wb.create_sheet(title="Predicted vs Actual")
        _wo_header_row(
            ws2,
            s2_headers,
            lambda idx: (
                fill_id_header
                if idx <= 11
                else (
                    fill_oor_header
                    if idx <= 14
                    else (fill_pred_header if idx <= 22 else (fill_rec_header if idx <= 30 else fill_param_header))
                )
            ),
        )
        for b in defect_comparison_rows:
            ws2.append(_sheet2_row_values(b))

        ws3 = wb.create_sheet(title="Prediction Accuracy")
        ws3.append(["NEURIOT LABS - PREDICTION ACCURACY REPORT"])
        ws3.append([accuracy_report.accuracy_interpretation_note])
        ws3.append([])
        ws3.append(["Metric", "Value", "Detail"])
        ws3.append(["Overall Accuracy", f"{accuracy_report.overall_accuracy_pct}%", f"{accuracy_report.true_ok_count + accuracy_report.true_ng_count} of {accuracy_report.total_parts_evaluated}"])
        ws3.append(["OK Specificity", f"{accuracy_report.ok_accuracy_pct}%", f"{accuracy_report.true_ok_count} of {accuracy_report.actual_ok_count}"])
        ws3.append(["NG Recall (All Defects)", f"{accuracy_report.ng_accuracy_pct}%", f"{accuracy_report.true_ng_count} of {accuracy_report.actual_ng_count}"])
        ws3.append(["NG Recall (6-Cat In-Scope)", f"{accuracy_report.ng_in_scope_recall_pct}%", f"{accuracy_report.true_ng_in_scope_count} of {accuracy_report.actual_ng_in_scope_count} (Other-only: {accuracy_report.actual_ng_other_only_count})"])
        ws3.append(["Balanced Accuracy", f"{accuracy_report.balanced_accuracy_pct}%", f"Precision {accuracy_report.part_precision_pct}% | F1 {accuracy_report.f1_score_pct}%"])
        ws3.append(["Max Model Score", f"{accuracy_report.max_calibrated_prob_pct}% cal", f"Implied raw {accuracy_report.max_implied_raw_prob_pct}% (k={accuracy_report.calibration_k_used}, gate >60%)"])
        ws3.append(["Part Scan Coverage", f"{filter_counts.coverage_pct}%", f"{filter_counts.scanned_parts} scanned / {filter_counts.total_parts} total (Pending: {filter_counts.pending_inspection}, Overdue: {filter_counts.overdue_inspection})"])
        ws3.append([])
        ws3.append(["Defect Category", "Predicted", "Gains", "Losses", "Precision %", "Actual Recorded", "Missed (FN)", "Recall %"])
        for item in accuracy_report.breakdown:
            ws3.append([item.defect_type, item.predicted_count, item.gains, item.losses, f"{item.accuracy_pct}%", item.actual_count, item.missed_count, f"{item.recall_pct}%"])
        ws3.append([])
        ws3.append(["Part Serial", "Customer QR", "Status", "Inspection State", "Prescription ID", "Machine ID", "Die ID", "Date", "Time", "Defect Type", "Predicted", "Recorded", "Outcome"])
        for row_item in accuracy_report.audit_rows + accuracy_report.missed_defects:
            ws3.append([
                row_item.part_serial, row_item.customer_qr, row_item.status or "-",
                row_item.inspection_state or "-", row_item.prescription_id, row_item.machine_id,
                row_item.die_id, row_item.manufactured_date, row_item.manufactured_time,
                row_item.defect_type, row_item.predicted_label, row_item.recorded_label, row_item.outcome,
            ])

        ws4 = wb.create_sheet(title="Hourly Mismatches")
        ws4.append(["SECTION 1: RECIPE COMPLIANCE (SUGGESTED PRESCRIPTION VS. MACHINE SETPOINTS)"])
        ws4.append([
            "Manufactured Date", "Hour Window (IST)", "Machine ID", "Die ID", "Total Shots",
            "Setpoint-Covered Shots", "Missing-Setpoint Shots", "Deviated Shots", "Deviation Rate %",
            "Deviated Params", "Unavailable PLC Params", "Lower Limit Mismatches", "Upper Limit Mismatches", "Status",
        ])
        for rhr in recipe_hourly_rows:
            ws4.append([
                rhr.date, rhr.hour_window, rhr.machine_id, rhr.die_id, rhr.total_shots,
                rhr.setpoint_covered_shots, rhr.missing_setpoint_shots, rhr.mismatched_shots,
                f"{rhr.mismatch_rate_pct}%", rhr.deviated_parameters_count,
                "; ".join(rhr.unavailable_parameters) if rhr.unavailable_parameters else "—",
                "; ".join(rhr.lower_mismatches) if rhr.lower_mismatches else "—",
                "; ".join(rhr.upper_mismatches) if rhr.upper_mismatches else "—",
                rhr.status,
            ])
        ws4.append([])
        ws4.append(["SECTION 2: PROCESS STABILITY (ACTUAL SENSOR DRIFT & DEFECT REJECTIONS)"])
        ws4.append([
            "Manufactured Date", "Hour Window (IST)", "Machine ID", "Die ID", "Total Shots",
            "Shots with Mismatches (≥1 OOR)", "Mismatch Rate %", "Recorded Rejections",
            "AI Predicted Defects", "Out-of-Range Parameter Drift", "Process Health Status",
        ])
        for hr in hourly_rows:
            health_label = "CRITICAL DEVIATION" if hr.mismatch_rate_pct >= 15 else ("ELEVATED" if hr.mismatch_rate_pct > 0 else "NOMINAL")
            ws4.append([
                hr.date, hr.hour_window, hr.machine_id, hr.die_id, hr.total_shots,
                hr.mismatched_shots, f"{hr.mismatch_rate_pct}%", hr.recorded_defects,
                hr.predicted_defects, hr.top_deviations, health_label,
            ])

        excel_stream = io.BytesIO()
        wb.save(excel_stream)
        excel_stream.seek(0)
        return excel_stream

    # =========================================================================
    # SHEET 1: Prescription history (Richly Styled)
    # =========================================================================
    ws1 = wb.active
    ws1.title = "Prescription history"
    ws1.views.sheetView[0].showGridLines = True

    ws1.merge_cells("A1:H1")
    ws1["A1"] = "Identification & Effective Window"
    ws1["A1"].fill = fill_id_header
    ws1["A1"].font = font_top_header
    ws1["A1"].alignment = align_center

    total_param_cols = len(REPORT_PARAMETERS) * 3
    end_col_letter = get_column_letter(8 + total_param_cols)
    ws1.merge_cells(f"I1:{end_col_letter}1")
    ws1["I1"] = "Prescribed Parameters (with Engineering Units)"
    ws1["I1"].fill = fill_presc_header
    ws1["I1"].font = font_top_header
    ws1["I1"].alignment = align_center

    for col_idx, h_text in enumerate(s1_headers, 1):
        cell = ws1.cell(row=2, column=col_idx, value=h_text)
        cell.font = font_sub_header
        cell.fill = fill_id_header if col_idx <= 8 else fill_presc_header
        cell.alignment = align_center
        cell.border = header_border

    current_row = 3
    for r in prescribed_rows:
        row_values = _sheet1_row_values(r)
        for col_idx, val in enumerate(row_values, 1):
            cell = ws1.cell(row=current_row, column=col_idx, value=val)
            cell.font = font_data_bold if col_idx in [1, 2, 3, 7] else font_data
            cell.alignment = align_left if col_idx <= 6 else align_center
            cell.border = thin_border
            if col_idx == 7:
                cell.fill = fill_compliant if r.is_active else fill_zebra
            elif current_row % 2 == 0:
                cell.fill = fill_zebra
        current_row += 1

    fn_cell = ws1.cell(
        row=current_row + 1,
        column=1,
        value="Responsible: Neuriot labs | Note: Includes prescriptions created in period plus active/prior versions referenced by parts (id_calibration_used).",
    )
    fn_cell.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    for c_idx in range(1, len(s1_headers) + 1):
        col_letter = get_column_letter(c_idx)
        ws1.column_dimensions[col_letter].width = 20 if c_idx <= 8 else 15

    # =========================================================================
    # SHEET 2: Predicted vs Actual
    # =========================================================================
    ws2 = wb.create_sheet(title="Predicted vs Actual")
    ws2.views.sheetView[0].showGridLines = True

    ws2.merge_cells("A1:K1")
    ws2["A1"] = "Identification & Traceability"
    ws2["A1"].fill = fill_id_header
    ws2["A1"].font = font_top_header
    ws2["A1"].alignment = align_center

    ws2.merge_cells("L1:N1")
    ws2["L1"] = "Parameter Health (OOR)"
    ws2["L1"].fill = fill_oor_header
    ws2["L1"].font = font_top_header
    ws2["L1"].alignment = align_center

    ws2.merge_cells("O1:V1")
    ws2["O1"] = "Predicted (Defects)"
    ws2["O1"].fill = fill_pred_header
    ws2["O1"].font = font_top_header
    ws2["O1"].alignment = align_center

    ws2.merge_cells("W1:AD1")
    ws2["W1"] = "Recorded (Defects)"
    ws2["W1"].fill = fill_rec_header
    ws2["W1"].font = font_top_header
    ws2["W1"].alignment = align_center

    total_param_len = len(REPORT_PARAMETERS)
    param_start_col = 31
    param_end_col = param_start_col + total_param_len - 1
    param_start_letter = get_column_letter(param_start_col)
    param_end_letter = get_column_letter(param_end_col)
    ws2.merge_cells(f"{param_start_letter}1:{param_end_letter}1")
    ws2[f"{param_start_letter}1"] = "Actual Operating Parameters (Recorded in IoT with Units)"
    ws2[f"{param_start_letter}1"].fill = fill_param_header
    ws2[f"{param_start_letter}1"].font = font_top_header
    ws2[f"{param_start_letter}1"].alignment = align_center

    for col_idx, h_text in enumerate(s2_headers, 1):
        cell = ws2.cell(row=2, column=col_idx, value=h_text)
        cell.font = font_sub_header
        if col_idx <= 11:
            cell.fill = fill_id_header
        elif col_idx <= 14:
            cell.fill = fill_oor_header
        elif col_idx <= 22:
            cell.fill = fill_pred_header
        elif col_idx <= 30:
            cell.fill = fill_rec_header
        else:
            cell.fill = fill_param_header
        cell.alignment = align_center
        cell.border = header_border

    current_row = 3
    for b in defect_comparison_rows:
        row_vals = _sheet2_row_values(b)
        for col_idx, val in enumerate(row_vals, 1):
            cell = ws2.cell(row=current_row, column=col_idx, value=val)
            cell.font = font_data_bold if col_idx in [4, 7, 9, 10, 12, 15, 23] else font_data
            cell.alignment = align_center
            cell.border = thin_border
            if current_row % 2 == 0:
                cell.fill = fill_zebra
        current_row += 1

    fn_cell2 = ws2.cell(
        row=current_row + 1,
        column=1,
        value="Responsible: Neuriot labs | Timeline: PLC shots enter as IN_PROGRESS; Customer QR & inspection update within 72h. Status IN_PROGRESS + Recorded DEFECT indicates a preliminary defect tag prior to final disposition.",
    )
    fn_cell2.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    col_widths_s2 = {
        1: 15, 2: 13, 3: 16, 4: 10, 5: 16, 6: 14, 7: 18, 8: 22, 9: 15, 10: 28, 11: 15,
        12: 15, 13: 16, 14: 26,
        15: 12, 16: 22, 17: 14, 18: 14, 19: 14, 20: 14, 21: 14, 22: 14,
        23: 12, 24: 14, 25: 14, 26: 14, 27: 14, 28: 14, 29: 14, 30: 12,
    }
    for c_idx in range(31, 31 + len(REPORT_PARAMETERS)):
        col_widths_s2[c_idx] = 18
    for c_idx, w in col_widths_s2.items():
        ws2.column_dimensions[get_column_letter(c_idx)].width = w

    # =========================================================================
    # SHEET 3: Prediction Accuracy
    # =========================================================================
    ws3 = wb.create_sheet(title="Prediction Accuracy")
    ws3.views.sheetView[0].showGridLines = True

    ws3.merge_cells("A1:M1")
    ws3["A1"] = "NEURIOT LABS - PREDICTION ACCURACY & RECONCILIATION REPORT"
    ws3["A1"].fill = fill_id_header
    ws3["A1"].font = font_top_header
    ws3["A1"].alignment = align_center

    ws3.merge_cells("A2:M2")
    ws3["A2"] = (
        f"Die: {die or 'All'} | Machine: {machine or 'All'} | Period: {period.upper()} | "
        f"Coverage: {filter_counts.scanned_parts}/{filter_counts.total_parts} ({filter_counts.coverage_pct}%) | "
        f"Pending (<72h): {filter_counts.pending_inspection} | Overdue (>72h): {filter_counts.overdue_inspection}"
    )
    ws3["A2"].fill = PatternFill(start_color="203764", end_color="203764", fill_type="solid")
    ws3["A2"].font = Font(name=font_family, size=9, italic=True, color="D9E1F2")
    ws3["A2"].alignment = align_center

    ws3.merge_cells("A3:M3")
    ws3["A3"] = accuracy_report.accuracy_interpretation_note
    ws3["A3"].fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
    ws3["A3"].font = Font(name=font_family, size=9, bold=True, color="7F6000")
    ws3["A3"].alignment = align_left

    kpis_row1 = [
        ("Overall Accuracy (TN+TP / Total)", f"{accuracy_report.overall_accuracy_pct}%", "A5:C5", "A6:C6"),
        ("OK Specificity (TN / Actual OK)", f"{accuracy_report.ok_accuracy_pct}% ({accuracy_report.true_ok_count}/{accuracy_report.actual_ok_count})", "D5:F5", "D6:F6"),
        ("NG Recall (TP / All Actual NG)", f"{accuracy_report.ng_accuracy_pct}% ({accuracy_report.true_ng_count}/{accuracy_report.actual_ng_count})", "G5:I5", "G6:I6"),
        ("Balanced Accuracy ((Spec+Rec)/2)", f"{accuracy_report.balanced_accuracy_pct}%", "J5:M5", "J6:M6"),
    ]
    kpis_row2 = [
        ("6-Cat In-Scope NG Recall", f"{accuracy_report.ng_in_scope_recall_pct}% ({accuracy_report.true_ng_in_scope_count}/{accuracy_report.actual_ng_in_scope_count})", "A8:C8", "A9:C9"),
        ("Other-Only Defects (Out of Scope)", f"{accuracy_report.actual_ng_other_only_count} parts", "D8:F8", "D9:F9"),
        ("Part Precision / F1 Score", f"{accuracy_report.part_precision_pct}% / {accuracy_report.f1_score_pct}%", "G8:I8", "G9:I9"),
        ("Max Score (Calibrated / Implied Raw)", f"{accuracy_report.max_calibrated_prob_pct:.1f}% / {accuracy_report.max_implied_raw_prob_pct:.1f}%", "J8:M8", "J9:M9"),
    ]
    for label, val, lbl_range, val_range in kpis_row1 + kpis_row2:
        ws3.merge_cells(lbl_range)
        ws3.merge_cells(val_range)
        top_cell = ws3[lbl_range.split(":")[0]]
        top_cell.value = label
        top_cell.font = font_sub_header
        top_cell.fill = fill_presc_header
        top_cell.alignment = align_center
        top_cell.border = header_border

        v_cell = ws3[val_range.split(":")[0]]
        v_cell.value = val
        v_cell.font = font_kpi_val
        v_cell.fill = fill_metric_kpi
        v_cell.alignment = align_center
        v_cell.border = thin_border

    # Confusion Matrix & Scope Reconciliation Block
    ws3.merge_cells("A11:D11")
    ws3["A11"] = "Part-Level Confusion Matrix (Evaluated Completed Parts)"
    ws3["A11"].fill = fill_id_header
    ws3["A11"].font = font_top_header
    ws3["A11"].alignment = align_center

    cm_rows = [
        ["Actual \\ Predicted", "Predicted OK", "Predicted DEFECT", "Actual Total"],
        ["Actual OK", accuracy_report.true_ok_count, accuracy_report.false_ng_count, accuracy_report.actual_ok_count],
        ["Actual DEFECT (All Categories)", accuracy_report.false_ok_count, accuracy_report.true_ng_count, accuracy_report.actual_ng_count],
        ["  ↳ 6-Category Model Scope", accuracy_report.actual_ng_in_scope_count - accuracy_report.true_ng_in_scope_count, accuracy_report.true_ng_in_scope_count, accuracy_report.actual_ng_in_scope_count],
        ["  ↳ Other-Only (Out of Scope)", accuracy_report.actual_ng_other_only_count, 0, accuracy_report.actual_ng_other_only_count],
    ]
    for offset, row_vals in enumerate(cm_rows):
        rr = 12 + offset
        for cc, val in enumerate(row_vals, 1):
            c = ws3.cell(row=rr, column=cc, value=val)
            c.font = font_sub_header if offset == 0 else (font_data_bold if cc in (1, 4) else font_data)
            c.fill = fill_presc_header if offset == 0 else (fill_metric_kpi if offset == 2 and cc == 4 else (fill_zebra if rr % 2 == 0 else PatternFill(fill_type=None)))
            c.alignment = align_left if cc == 1 else align_center
            c.border = thin_border

    # Table 1: Defect Category Breakdown
    r_idx = 18
    ws3.merge_cells(f"A{r_idx}:H{r_idx}")
    ws3[f"A{r_idx}"] = "Defect Type Breakdown (Target 6 Defects)"
    ws3[f"A{r_idx}"].fill = fill_presc_header
    ws3[f"A{r_idx}"].font = font_top_header
    ws3[f"A{r_idx}"].alignment = align_center
    r_idx += 1

    breakdown_headers = [
        "Defect Type",
        "Predicted Sample",
        "Confirmed (Gains)",
        "False Alarms (Losses)",
        "Precision (%)",
        "Actual Recorded",
        "Missed (FN)",
        "Recall (%)",
    ]
    for col_idx, h in enumerate(breakdown_headers, 1):
        cell = ws3.cell(row=r_idx, column=col_idx, value=h)
        cell.font = font_sub_header
        cell.fill = fill_id_header
        cell.alignment = align_center
        cell.border = header_border
    r_idx += 1

    for item in accuracy_report.breakdown:
        ws3.cell(row=r_idx, column=1, value=item.defect_type).alignment = align_left
        ws3.cell(row=r_idx, column=2, value=item.predicted_count).alignment = align_center
        ws3.cell(row=r_idx, column=3, value=item.gains).alignment = align_center
        ws3.cell(row=r_idx, column=4, value=item.losses).alignment = align_center
        ws3.cell(row=r_idx, column=5, value=f"{item.accuracy_pct}%").alignment = align_center
        ws3.cell(row=r_idx, column=6, value=item.actual_count).alignment = align_center
        ws3.cell(row=r_idx, column=7, value=item.missed_count).alignment = align_center
        ws3.cell(row=r_idx, column=8, value=f"{item.recall_pct}%").alignment = align_center
        for c in range(1, 9):
            cell = ws3.cell(row=r_idx, column=c)
            cell.font = font_data_bold if c in [1, 5, 8] else font_data
            cell.border = thin_border
            if r_idx % 2 == 0:
                cell.fill = fill_zebra
        r_idx += 1

    ws3.cell(row=r_idx, column=1, value="Total / Part-Level Overall").alignment = align_left
    ws3.cell(row=r_idx, column=2, value=accuracy_report.sample_size).alignment = align_center
    ws3.cell(row=r_idx, column=3, value=accuracy_report.total_gains).alignment = align_center
    ws3.cell(row=r_idx, column=4, value=accuracy_report.total_losses).alignment = align_center
    ws3.cell(row=r_idx, column=5, value=f"{accuracy_report.part_precision_pct}%").alignment = align_center
    ws3.cell(row=r_idx, column=6, value=accuracy_report.actual_ng_in_scope_count).alignment = align_center
    ws3.cell(row=r_idx, column=7, value=accuracy_report.false_ok_count).alignment = align_center
    ws3.cell(row=r_idx, column=8, value=f"{accuracy_report.ng_accuracy_pct}%").alignment = align_center
    for c in range(1, 9):
        cell = ws3.cell(row=r_idx, column=c)
        cell.font = font_data_bold
        cell.fill = fill_metric_kpi
        cell.border = header_border
    r_idx += 2

    # Table 2: Part-Level Audit Log (Gains, Losses & Missed Defects)
    combined_audit = accuracy_report.audit_rows + accuracy_report.missed_defects
    ws3.merge_cells(f"A{r_idx}:M{r_idx}")
    ws3[f"A{r_idx}"] = f"Part-Level Prediction Audit Log (Gains, Losses & Missed Defects — {len(combined_audit):,} rows)"
    ws3[f"A{r_idx}"].fill = fill_pred_header
    ws3[f"A{r_idx}"].font = font_top_header
    ws3[f"A{r_idx}"].alignment = align_center
    r_idx += 1

    audit_headers = [
        "Part Serial",
        "Customer QR",
        "Status",
        "Inspection State",
        "Prescription ID",
        "Machine ID",
        "Die ID",
        "Manufactured Date",
        "Manufactured Time",
        "Defect Type",
        "Predicted Flag",
        "Actual Recorded",
        "Outcome",
    ]
    for col_idx, h in enumerate(audit_headers, 1):
        cell = ws3.cell(row=r_idx, column=col_idx, value=h)
        cell.font = font_sub_header
        cell.fill = fill_id_header
        cell.alignment = align_center
        cell.border = header_border
    r_idx += 1

    for row_item in combined_audit:
        ws3.cell(row=r_idx, column=1, value=row_item.part_serial).alignment = align_center
        ws3.cell(row=r_idx, column=2, value=row_item.customer_qr).alignment = align_center
        ws3.cell(row=r_idx, column=3, value=row_item.status or "-").alignment = align_center
        ws3.cell(row=r_idx, column=4, value=row_item.inspection_state or "-").alignment = align_center
        ws3.cell(row=r_idx, column=5, value=row_item.prescription_id).alignment = align_center
        ws3.cell(row=r_idx, column=6, value=row_item.machine_id).alignment = align_center
        ws3.cell(row=r_idx, column=7, value=row_item.die_id).alignment = align_center
        ws3.cell(row=r_idx, column=8, value=row_item.manufactured_date).alignment = align_center
        ws3.cell(row=r_idx, column=9, value=row_item.manufactured_time).alignment = align_center
        ws3.cell(row=r_idx, column=10, value=row_item.defect_type).alignment = align_left
        ws3.cell(row=r_idx, column=11, value=row_item.predicted_label).alignment = align_center
        ws3.cell(row=r_idx, column=12, value=row_item.recorded_label).alignment = align_center

        outcome_cell = ws3.cell(row=r_idx, column=13, value=row_item.outcome)
        outcome_cell.alignment = align_center
        if row_item.outcome == "GAIN":
            outcome_cell.fill = fill_gain
            outcome_cell.font = font_gain
        else:
            outcome_cell.fill = fill_loss
            outcome_cell.font = font_loss

        for c in range(1, 13):
            cell = ws3.cell(row=r_idx, column=c)
            cell.font = font_data_bold if c in [1, 10] else font_data
            cell.border = thin_border
            if r_idx % 2 == 0:
                cell.fill = fill_zebra
        outcome_cell.border = thin_border
        r_idx += 1

    fn_cell3 = ws3.cell(row=r_idx + 1, column=1, value="Responsible: Neuriot labs")
    fn_cell3.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    col_widths_s3 = {
        1: 18, 2: 22, 3: 15, 4: 26, 5: 16, 6: 16, 7: 10,
        8: 16, 9: 14, 10: 22, 11: 18, 12: 18, 13: 14,
    }
    for c_idx, w in col_widths_s3.items():
        ws3.column_dimensions[get_column_letter(c_idx)].width = w

    # =========================================================================
    # SHEET 4: Hourly Parameter Mismatches (Dual Audit: Recipe & Process)
    # =========================================================================
    ws4 = wb.create_sheet(title="Hourly Mismatches")
    ws4.views.sheetView[0].showGridLines = True

    ws4.merge_cells("A1:N1")
    ws4["A1"] = "HOURLY PARAMETER MISMATCH REPORT (DUAL AUDIT: RECIPE & PROCESS)"
    ws4["A1"].fill = fill_id_header
    ws4["A1"].font = font_top_header
    ws4["A1"].alignment = align_center

    tot_recipe_shots = sum(r.total_shots for r in recipe_hourly_rows)
    tot_cov_shots = sum(r.setpoint_covered_shots for r in recipe_hourly_rows)
    tot_miss_cov = sum(r.missing_setpoint_shots for r in recipe_hourly_rows)
    ws4.merge_cells("A2:N2")
    ws4["A2"] = (
        f"Die: {die or 'All'} | Machine: {machine or 'All'} | Period: {period.upper()} | "
        f"Reconciled Shots: {tot_recipe_shots:,} Total = {tot_cov_shots:,} With PLC Setpoints + {tot_miss_cov:,} Without PLC Setpoints • Neuriot labs"
    )
    ws4["A2"].fill = PatternFill(start_color="203764", end_color="203764", fill_type="solid")
    ws4["A2"].font = Font(name=font_family, size=9, italic=True, color="D9E1F2")
    ws4["A2"].alignment = align_center

    # ─── SECTION 1: RECIPE COMPLIANCE ─────────────────
    ws4.merge_cells("A4:N4")
    ws4["A4"] = "SECTION 1: RECIPE COMPLIANCE (SUGGESTED PRESCRIPTION VS. MACHINE SETPOINTS)"
    ws4["A4"].fill = fill_recipe_header
    ws4["A4"].font = font_top_header
    ws4["A4"].alignment = align_center

    ws4.merge_cells("A5:N5")
    ws4["A5"] = "Tracks genuine setpoint deviations (>=15% vs linked prescription) separately from unavailable/unconfigured PLC limits (0.00/NULL)."
    ws4["A5"].fill = fill_recipe_sub
    ws4["A5"].font = Font(name=font_family, size=9, italic=True, color="E8DAEF")
    ws4["A5"].alignment = align_center

    headers_sec1 = [
        "Manufactured Date",
        "Hour Window (IST)",
        "Machine ID",
        "Die ID",
        "Total Shots",
        "Setpoint-Covered Shots",
        "Missing-Setpoint Shots",
        "Deviated Shots",
        "Deviation Rate %",
        "Deviated Params",
        "Unavailable PLC Setpoints (0/NULL)",
        "Lower Limit Mismatches (Δ Lower)",
        "Upper Limit Mismatches (Δ Upper)",
        "Recipe Compliance Status",
    ]
    for col_idx, h_text in enumerate(headers_sec1, 1):
        cell = ws4.cell(row=6, column=col_idx, value=h_text)
        cell.font = font_sub_header
        cell.fill = fill_recipe_header
        cell.alignment = align_center
        cell.border = header_border

    r_idx4 = 7
    if not recipe_hourly_rows:
        ws4.merge_cells(f"A{r_idx4}:N{r_idx4}")
        cell_empty = ws4[f"A{r_idx4}"]
        cell_empty.value = "No hourly recipe records found for this selection."
        cell_empty.font = font_sub_header
        cell_empty.alignment = align_center
        r_idx4 += 1
    else:
        for rhr in recipe_hourly_rows:
            unavail_text = "; ".join(rhr.unavailable_parameters) if rhr.unavailable_parameters else "—"
            lower_text = "; ".join(rhr.lower_mismatches) if rhr.lower_mismatches else "— (All configured limits in range)"
            upper_text = "; ".join(rhr.upper_mismatches) if rhr.upper_mismatches else "— (All configured limits in range)"
            row_vals_sec1 = [
                rhr.date,
                rhr.hour_window,
                rhr.machine_id,
                rhr.die_id,
                rhr.total_shots,
                rhr.setpoint_covered_shots,
                rhr.missing_setpoint_shots,
                rhr.mismatched_shots,
                f"{rhr.mismatch_rate_pct}%",
                rhr.deviated_parameters_count,
                unavail_text,
                lower_text,
                upper_text,
                rhr.status,
            ]
            for c_idx, val in enumerate(row_vals_sec1, 1):
                cell = ws4.cell(row=r_idx4, column=c_idx, value=val)
                cell.font = font_data_bold if c_idx in [5, 6, 8, 9, 10, 14] else font_data
                cell.alignment = align_left if c_idx in [11, 12, 13] else align_center
                cell.border = thin_border
                if c_idx == 14:
                    cell.fill = fill_compliant if rhr.status == "COMPLIANT" else (fill_zebra if rhr.status == "NO SETPOINTS" else fill_deviation)
                elif r_idx4 % 2 == 0:
                    cell.fill = fill_zebra
            r_idx4 += 1

        # Reconciliation Total Row
        tot_vals = [
            "TOTAL",
            f"{len(recipe_hourly_rows)} windows",
            machine or "All",
            die or "All",
            tot_recipe_shots,
            tot_cov_shots,
            tot_miss_cov,
            sum(r.mismatched_shots for r in recipe_hourly_rows),
            "—",
            "—",
            "—",
            "—",
            "—",
            "RECONCILED",
        ]
        for c_idx, val in enumerate(tot_vals, 1):
            cell = ws4.cell(row=r_idx4, column=c_idx, value=val)
            cell.font = font_data_bold
            cell.fill = fill_metric_kpi
            cell.alignment = align_center
            cell.border = header_border
        r_idx4 += 1

    r_idx4 += 2

    # ─── SECTION 2: PROCESS STABILITY (ACTUAL VS RANGE) ──────────────────
    ws4.merge_cells(f"A{r_idx4}:K{r_idx4}")
    ws4[f"A{r_idx4}"] = "SECTION 2: PROCESS STABILITY (ACTUAL SENSOR DRIFT & DEFECT REJECTIONS)"
    ws4[f"A{r_idx4}"].fill = fill_oor_header
    ws4[f"A{r_idx4}"].font = font_top_header
    ws4[f"A{r_idx4}"].alignment = align_center
    r_idx4 += 1

    ws4.merge_cells(f"A{r_idx4}:K{r_idx4}")
    ws4[f"A{r_idx4}"] = "Shift Audit: Tracks physical parameter readings drifting out-of-range (≥1 OOR) and shop-floor rejections"
    ws4[f"A{r_idx4}"].fill = PatternFill(start_color="3D2314", end_color="3D2314", fill_type="solid")
    ws4[f"A{r_idx4}"].font = Font(name=font_family, size=9, italic=True, color="FADBD8")
    ws4[f"A{r_idx4}"].alignment = align_center
    r_idx4 += 1

    headers_sec2 = [
        "Manufactured Date",
        "Hour Window (IST)",
        "Machine ID",
        "Die ID",
        "Total Shots",
        "Shots with Mismatches (≥1 OOR)",
        "Mismatch Rate %",
        "Recorded Rejections",
        "AI Predicted Defects",
        "Out-of-Range Parameter Drift",
        "Process Health Status",
    ]
    for col_idx, h_text in enumerate(headers_sec2, 1):
        cell = ws4.cell(row=r_idx4, column=col_idx, value=h_text)
        cell.font = font_sub_header
        cell.fill = fill_oor_header
        cell.alignment = align_center
        cell.border = header_border
    r_idx4 += 1

    if not hourly_rows:
        ws4.merge_cells(f"A{r_idx4}:K{r_idx4}")
        cell_empty2 = ws4[f"A{r_idx4}"]
        cell_empty2.value = "No process out-of-range records found for this selection."
        cell_empty2.font = font_sub_header
        cell_empty2.alignment = align_center
        r_idx4 += 1
    else:
        for hr in hourly_rows:
            health_label = (
                "CRITICAL DEVIATION"
                if hr.mismatch_rate_pct >= 15
                else ("ELEVATED" if hr.mismatch_rate_pct > 0 else "NOMINAL")
            )
            top_drift = hr.top_deviations if hr.top_deviations else ("Drift observed" if hr.mismatched_shots > 0 else "— (All nominal)")
            row_vals_sec2 = [
                hr.date,
                hr.hour_window,
                hr.machine_id,
                hr.die_id,
                hr.total_shots,
                hr.mismatched_shots,
                f"{hr.mismatch_rate_pct}%",
                hr.recorded_defects,
                hr.predicted_defects,
                top_drift,
                health_label,
            ]
            for c_idx, val in enumerate(row_vals_sec2, 1):
                cell = ws4.cell(row=r_idx4, column=c_idx, value=val)
                cell.font = font_data_bold if c_idx in [5, 6, 7, 11] else font_data
                cell.alignment = align_left if c_idx == 10 else align_center
                cell.border = thin_border
                if c_idx == 11:
                    cell.fill = fill_compliant if health_label == "NOMINAL" else fill_deviation
                elif r_idx4 % 2 == 0:
                    cell.fill = fill_zebra
            r_idx4 += 1

    fn_cell4 = ws4.cell(row=r_idx4 + 1, column=1, value="Responsible: Neuriot labs")
    fn_cell4.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    col_widths_s4 = {
        1: 16, 2: 18, 3: 16, 4: 10, 5: 13, 6: 20, 7: 20,
        8: 15, 9: 16, 10: 15, 11: 36, 12: 40, 13: 40, 14: 22,
    }
    for c_idx, w in col_widths_s4.items():
        ws4.column_dimensions[get_column_letter(c_idx)].width = w

    excel_stream = io.BytesIO()
    wb.save(excel_stream)
    excel_stream.seek(0)
    return excel_stream

