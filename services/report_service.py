"""
Service layer for generating Quality and Prescription Reports.
Handles database querying for calibration ranges, part defects, predictions,
and generates multi-sheet Excel (.xlsx) workbooks matching RICO specifications.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta, date
import io
import logging
from typing import Any, Dict, List, Optional, Tuple, Union

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field
import psycopg2

from services.config import DB_CONFIG

logger = logging.getLogger(__name__)


# ─── Pydantic Schemas for Report Generation ──────────────────────────
class ParameterMinMeanMax(BaseModel):
    min: Union[float, int, str] = "-"
    mean: Union[float, int, str] = "-"
    max: Union[float, int, str] = "-"


class PrescribedParameterRow(BaseModel):
    machine_id: str
    die_id: str
    prescription_id: str
    date_provided: str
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
    status: str = ""                   # traceability status from rico.part.status
    prescription_id: str
    predicted: DefectPredictionMap
    recorded: DefectRecordedMap
    # OOR (out-of-range parameter) data from rico.part_quality
    monitor_verdict: str = ""          # e.g. "PASS" / "FAIL" from monitor_verdict column
    params_out_of_range: int = 0       # number of parameters outside calibrated range
    params_compared: int = 0           # number of parameters actually compared
    params_total: int = 0              # total parameters in the shot
    parameters: Dict[str, Any] = Field(default_factory=dict) # Core 23 process parameters


class MonthOption(BaseModel):
    value: str
    label: str


class ReportSummary(BaseModel):
    total_prescriptions: int
    total_parts: int
    die: str
    machine: str
    period: str
    matching_parts: int = 0
    preview_truncated: bool = False
    too_large: bool = False
    size_warning: Optional[str] = None
    available_months: List[MonthOption] = Field(default_factory=list)


class DefectAccuracyItem(BaseModel):
    defect_type: str
    predicted_count: int
    gains: int
    losses: int
    accuracy_pct: float


class AccuracyPartAuditRow(BaseModel):
    part_serial: str
    customer_qr: str
    status: str = ""                   # traceability status from rico.part.status
    prescription_id: str
    machine_id: str
    die_id: str
    manufactured_date: str
    manufactured_time: str
    defect_type: str
    predicted_label: str
    recorded_label: str
    outcome: str  # "GAIN" | "LOSS"


class PredictionAccuracyReport(BaseModel):
    sample_size: int
    total_gains: int
    total_losses: int
    overall_accuracy_pct: float
    ok_accuracy_pct: float = 100.0
    ng_accuracy_pct: float = 0.0
    total_parts_evaluated: int = 0
    unscanned_count: int = 0
    true_ok_count: int = 0
    true_ng_count: int = 0
    actual_ok_count: int = 0
    actual_ng_count: int = 0
    breakdown: List[DefectAccuracyItem] = Field(default_factory=list)
    audit_rows: List[AccuracyPartAuditRow] = Field(default_factory=list)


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
    mismatched_shots: int
    mismatch_rate_pct: float
    deviated_parameters_count: int
    lower_mismatches: List[str] = Field(default_factory=list)
    upper_mismatches: List[str] = Field(default_factory=list)
    deviated_parameters: List[str] = Field(default_factory=list)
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

TARGET_DEFECT_KEYS = ["Blow_Hole", "Non_filling", "Porosity", "Shrinkage", "Chipoff", "Crack"]

# India Standard Time (no DST) — report timestamps and production days are IST based.
IST = timezone(timedelta(hours=5, minutes=30), "IST")
PRODUCTION_DAY_START_HOUR = 6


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
REPORT_MAX_EXPORT_ROWS = 25000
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
) -> Tuple[bool, Optional[str]]:
    """Enforce month-by-month (<=31 days) window for detailed part reports."""
    p = (period or "").strip().lower()
    if p in ("all", "ytd", ""):
        return (
            False,
            "Reports are scoped to 1 month at a time (All Time / Year-to-Date is disabled to prevent timeouts). Please select a specific month or a date range up to 31 days.",
        )
    if p == "custom":
        if not start_date or not end_date:
            return (
                False,
                "Please select both From and To dates (maximum 31 days) to load Custom Range reports.",
            )
        try:
            d1 = date.fromisoformat(str(start_date)[:10])
            d2 = date.fromisoformat(str(end_date)[:10])
        except ValueError:
            return False, "Invalid custom date format. Expected YYYY-MM-DD."
        if d2 < d1:
            return False, "Custom Range 'To' date cannot be earlier than 'From' date."
        span_days = (d2 - d1).days + 1
        if span_days > REPORT_MAX_CUSTOM_DAYS:
            return (
                False,
                f"Selected Custom Range spans {span_days} days. Reports are limited to {REPORT_MAX_CUSTOM_DAYS} days (1 month) at a time so data loads reliably.",
            )
        return True, None
    if p in ("today", "last_7_days", "last_month") or _parse_month_token(p) is not None:
        return True, None
    return False, f"Unsupported report period '{period}'. Please select a month or ≤31-day window."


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
    period: str = "all",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[PrescribedParameterRow]:
    """
    Retrieve timestamped prescribed parameter calibrations from database.
    Falls back gracefully if database connection is unreachable.
    """
    conn = _get_db_conn()
    records: List[PrescribedParameterRow] = []
    start_bound, end_bound = _production_day_bounds(period, start_date, end_date)
    date_filter_active = (period or "all").lower() != "all"

    if conn:
        try:
            cur = conn.cursor()
            conditions = []
            params: List[Any] = []

            if die and die != "All":
                conditions.append("dc.id_die = %s")
                params.append(die)
            if machine and machine != "All":
                conditions.append("dc.id_machine = %s")
                params.append(machine)
            if start_bound is not None:
                conditions.append("dc.created_at >= %s")
                params.append(start_bound)
            if end_bound is not None:
                conditions.append("dc.created_at < %s")
                params.append(end_bound)

            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            limit_clause = f"LIMIT {int(limit) * 30}" if limit is not None else ""

            query = f"""
                SELECT 
                    dc.id_calibration,
                    dc.id_die,
                    COALESCE(m.name, dc.id_machine::text, 'UBE 850T-02') as machine_name,
                    COALESCE(dc.created_at, NOW()) as date_provided,
                    cp.parameter_name,
                    cp.baseline,
                    cp.lower_tolerance,
                    cp.upper_tolerance
                FROM die_calibration dc
                LEFT JOIN machine m ON dc.id_machine::text = m.id_machine::text
                LEFT JOIN calibration_parameter cp ON dc.id_calibration = cp.id_calibration
                {where_clause}
                ORDER BY dc.id_calibration DESC, cp.parameter_name
                {limit_clause};
            """
            cur.execute(query, tuple(params))
            rows = cur.fetchall()

            # Group rows by id_calibration
            grouped: Dict[int, Dict[str, Any]] = {}
            for row in rows:
                calib_id, die_id, machine_name, date_prov, param_name, baseline, lower_tol, upper_tol = row
                if calib_id not in grouped:
                    presc_id = str(calib_id)
                    grouped[calib_id] = {
                        "machine_id": machine_name or "UBE 850T-2",
                        "die_id": die_id or "S18",
                        "prescription_id": presc_id,
                        "date_provided": date_prov.strftime("%Y-%m-%d %H:%M") if hasattr(date_prov, "strftime") else str(date_prov),
                        "raw_params": {},
                    }
                if param_name:
                    grouped[calib_id]["raw_params"][param_name.strip().lower()] = {
                        "min": round(float(lower_tol), 2) if lower_tol is not None else "-",
                        "mean": round(float(baseline), 2) if baseline is not None else "-",
                        "max": round(float(upper_tol), 2) if upper_tol is not None else "-",
                    }

            for calib_id, item in grouped.items():
                param_dict: Dict[str, ParameterMinMeanMax] = {}
                for display_name, aliases in REPORT_PARAMETERS:
                    val_obj = None
                    for alias in aliases:
                        if alias.lower() in item["raw_params"]:
                            val_obj = item["raw_params"][alias.lower()]
                            break
                    if val_obj:
                        param_dict[display_name] = ParameterMinMeanMax(
                            min=val_obj["min"],
                            mean=val_obj["mean"],
                            max=val_obj["max"],
                        )
                    else:
                        param_dict[display_name] = ParameterMinMeanMax()

                records.append(
                    PrescribedParameterRow(
                        machine_id=item["machine_id"],
                        die_id=item["die_id"],
                        prescription_id=item["prescription_id"],
                        date_provided=item["date_provided"],
                        parameters=param_dict,
                    )
                )
            cur.close()
            conn.close()
        except Exception as exc:
            logger.warning("Error fetching calibration parameters from DB: %s", exc)
            if conn:
                conn.close()

    # Fallback default calibration sample if database has no rows yet
    if not records and not date_filter_active:
        target_dies = [die] if die and die != "All" else ["S18", "S17"]
        for d in target_dies:
            p_dict: Dict[str, ParameterMinMeanMax] = {}
            for name, _ in REPORT_PARAMETERS:
                p_dict[name] = ParameterMinMeanMax(min=10.0, mean=12.5, max=15.0)
            records.append(
                PrescribedParameterRow(
                    machine_id=str(machine) if machine and machine != "All" else "UBE 850T-2",
                    die_id=str(d),
                    prescription_id="75",
                    date_provided=datetime.now(IST).strftime("%Y-%m-%d 08:30"),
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

                today_str = datetime.now(IST).strftime("%Y-%m-%d")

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

                    recorded_data = DefectRecordedMap(
                        ok="DEFECT" if has_actual_defect else (part_st or "UNKNOWN").strip().upper(),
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

                    # --- Predicted defect logic ---
                    # Threshold: 60% probability AND >= 4 parameters out of range
                    # Both conditions must be met for the overall part to be called DEFECT.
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
                    status_val = str(part_st).strip() if part_st is not None else ""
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
                            status=status_val,
                            prescription_id=prescription_id_val,
                            predicted=predicted_data,
                            recorded=recorded_data,
                            monitor_verdict=part_mv,
                            params_out_of_range=part_oor,
                            params_compared=part_compared,
                            params_total=part_total,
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
                    status="Received",
                    prescription_id="75",
                    predicted=pred_map_fb,
                    recorded=rec_map_fb,
                    monitor_verdict=mv,
                    params_out_of_range=oor,
                    params_compared=23,
                    params_total=23,
                    parameters={p_name: 0.0 for p_name, _ in REPORT_PARAMETERS},
                )
            )

    return records


def compute_prediction_accuracy(
    part_defect_records: List[PartDefectComparisonRow],
) -> PredictionAccuracyReport:
    """
    Calculate prediction accuracy across the target 6 defect types.

    A per-defect prediction only counts toward the sample when the OVERALL part
    was flagged DEFECT — i.e. the dual gate was satisfied (prob > 60% AND
    params_out_of_range >= 4).  This keeps the accuracy metric consistent with
    the defect verdict shown in the UI.

      - GAIN: overall verdict == DEFECT AND defect of type T was recorded.
      - LOSS: overall verdict == DEFECT AND defect of type T was NOT recorded.
      - IGNORED: overall verdict == OK (dual gate not met), regardless of recording.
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
        label: {"predicted": 0, "gains": 0, "losses": 0}
        for _, label in defect_fields
    }
    audit_rows: List[AccuracyPartAuditRow] = []

    # Confusion matrix counters across scanned parts only
    total_parts_evaluated = 0
    unscanned_count = 0
    actual_ok_count = 0
    actual_ng_count = 0
    true_ok_count = 0
    true_ng_count = 0

    for r in part_defect_records:
        pred_verdict_str = str(r.predicted.ok).strip().upper()
        is_scanned = pred_verdict_str != "NOT SCANNED" and ((r.params_compared or 0) > 0 or bool(r.monitor_verdict) or pred_verdict_str in ("OK", "DEFECT"))
        if not is_scanned or pred_verdict_str == "NOT SCANNED":
            unscanned_count += 1
            continue

        verdict = str(r.recorded.ok).strip().upper()
        if verdict not in ("OK", "NG", "DEFECT"):
            continue  # Scanned, but no completed inspection or active defect to evaluate.
        total_parts_evaluated += 1
        rec_ok = verdict == "OK"
        pred_ok = pred_verdict_str == "OK"

        if rec_ok:
            actual_ok_count += 1
            if pred_ok:
                true_ok_count += 1
        else:
            actual_ng_count += 1
            if not pred_ok:
                true_ng_count += 1

        # Only consider this part for defect-specific gains/losses if the dual gate was passed (overall == DEFECT)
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
        acc = round((g_cnt / p_cnt) * 100, 1) if p_cnt > 0 else 0.0
        breakdown.append(
            DefectAccuracyItem(
                defect_type=label,
                predicted_count=p_cnt,
                gains=g_cnt,
                losses=l_cnt,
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

    return PredictionAccuracyReport(
        sample_size=total_predicted,
        total_gains=total_gains,
        total_losses=total_losses,
        overall_accuracy_pct=overall_acc,
        ok_accuracy_pct=ok_accuracy_pct,
        ng_accuracy_pct=ng_accuracy_pct,
        total_parts_evaluated=total_parts_evaluated,
        unscanned_count=unscanned_count,
        true_ok_count=true_ok_count,
        true_ng_count=true_ng_count,
        actual_ok_count=actual_ok_count,
        actual_ng_count=actual_ng_count,
        breakdown=breakdown,
        audit_rows=audit_rows,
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
    Compares the Machine Setpoint Parameters (from operating_parameter.recomended_*)
    against the Neuriot AI Prescribed Parameters (from calibration_parameter).
    Identifies hours where operators altered machine console setpoints away from the AI prescription.
    Pure dynamic DB-driven evaluation for any die (no hardcoded/static die arrays).
    """
    conn = _get_db_conn()
    if not conn:
        logger.warning("Database connection unavailable for fetch_hourly_recipe_mismatches")
        return []

    try:
        where_clauses = ["(op.recomended_baseline IS NOT NULL OR op.recomended_lower_tolerance IS NOT NULL)"]
        params: List[Any] = []

        if die and die != "All":
            where_clauses.append("p.id_die = %s")
            params.append(die)
        if machine and machine != "All":
            where_clauses.append("p.id_machine = %s")
            params.append(machine)

        period_start, period_end = _production_day_bounds(period, start_date, end_date)
        if period_start is not None:
            where_clauses.append("p.manufactored_on >= %s")
            params.append(period_start)
        if period_end is not None:
            where_clauses.append("p.manufactored_on < %s")
            params.append(period_end)

        where_sql = " AND ".join(where_clauses)

        query = f"""
            SELECT 
                TO_CHAR(p.manufactored_on AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD') as mfg_date,
                EXTRACT(HOUR FROM p.manufactored_on AT TIME ZONE 'Asia/Kolkata')::int as mfg_hour,
                p.id_machine,
                p.id_die,
                COUNT(DISTINCT p.id_part) as total_shots,
                op.parameter_name,
                AVG(op.recomended_baseline) as avg_set_baseline,
                AVG(op.recomended_lower_tolerance) as avg_set_lower,
                AVG(op.recomended_upper_tolerance) as avg_set_upper,
                cp.baseline as sug_baseline,
                cp.lower_tolerance as sug_lower,
                cp.upper_tolerance as sug_upper
            FROM rico.part p
            JOIN rico.operating_parameter op ON op.id_part = p.id_part
            LEFT JOIN (
                SELECT DISTINCT ON (id_die, parameter_name) id_die, parameter_name, baseline, lower_tolerance, upper_tolerance
                FROM rico.calibration_parameter
                ORDER BY id_die, parameter_name, id_calibration DESC
            ) cp ON cp.id_die = p.id_die AND cp.parameter_name = op.parameter_name
            WHERE {where_sql}
            GROUP BY mfg_date, mfg_hour, p.id_machine, p.id_die, op.parameter_name, cp.baseline, cp.lower_tolerance, cp.upper_tolerance
            ORDER BY mfg_date DESC, mfg_hour DESC;
        """

        with conn.cursor() as cur:
            cur.execute(query, tuple(params))
            rows = cur.fetchall()

            if not rows:
                return []

            hourly_buckets: Dict[Tuple[str, int, str, str], Dict[str, Any]] = {}
            for r in rows:
                mfg_date = str(r[0])
                mfg_hour = int(r[1]) if r[1] is not None else 0
                mach_id = str(r[2] or "UBE 850T-2")
                die_id = str(r[3] or die or "Unknown")
                tot_shots = int(r[4] or 0)
                param_name = str(r[5] or "")

                set_b = float(r[6]) if r[6] is not None else None
                set_l = float(r[7]) if r[7] is not None else None
                set_u = float(r[8]) if r[8] is not None else None

                sug_b = float(r[9]) if r[9] is not None else None
                sug_l = float(r[10]) if r[10] is not None else None
                sug_u = float(r[11]) if r[11] is not None else None

                key = (mfg_date, mfg_hour, mach_id, die_id)
                if key not in hourly_buckets:
                    hourly_buckets[key] = {
                        "total_shots": tot_shots,
                        "lower_deviations": [],
                        "upper_deviations": [],
                        "deviations": [],
                    }
                else:
                    hourly_buckets[key]["total_shots"] = max(hourly_buckets[key]["total_shots"], tot_shots)

                # Check Lower tolerance deviation vs AI prescription
                if set_l is not None and sug_l is not None:
                    diff_pct_l = ((set_l - sug_l) / abs(sug_l) * 100.0) if sug_l != 0 else (100.0 if set_l != 0 else 0.0)
                    if abs(diff_pct_l) >= 15.0 or (sug_l != 0 and set_l == 0):
                        l_txt = f"{param_name}: Set {set_l:.2f} vs Sug {sug_l:.2f} ({diff_pct_l:+.1f}%)"
                        if l_txt not in hourly_buckets[key]["lower_deviations"]:
                            hourly_buckets[key]["lower_deviations"].append(l_txt)
                            hourly_buckets[key]["deviations"].append(f"Lower {l_txt}")

                # Check Upper tolerance deviation vs AI prescription
                if set_u is not None and sug_u is not None:
                    diff_pct_u = ((set_u - sug_u) / abs(sug_u) * 100.0) if sug_u != 0 else (100.0 if set_u != 0 else 0.0)
                    if abs(diff_pct_u) >= 15.0 or (sug_u != 0 and set_u == 0):
                        u_txt = f"{param_name}: Set {set_u:.2f} vs Sug {sug_u:.2f} ({diff_pct_u:+.1f}%)"
                        if u_txt not in hourly_buckets[key]["upper_deviations"]:
                            hourly_buckets[key]["upper_deviations"].append(u_txt)
                            hourly_buckets[key]["deviations"].append(f"Upper {u_txt}")

            res: List[HourlyRecipeMismatchRow] = []
            for (m_date, m_hour, m_mach, m_die), data in hourly_buckets.items():
                h_win = f"{m_hour:02d}:00 - {(m_hour + 1) % 24:02d}:00"
                l_devs = data["lower_deviations"]
                u_devs = data["upper_deviations"]
                all_devs = data["deviations"]
                unique_param_names = set(
                    [x.split(":")[0].strip() for x in l_devs] +
                    [x.split(":")[0].strip() for x in u_devs]
                )
                dev_count = len(unique_param_names)
                tot = data["total_shots"]
                mismatched_shots = tot if dev_count > 0 else 0
                rate = 100.0 if dev_count > 0 else 0.0
                status_label = "MISMATCH DETECTED" if dev_count > 0 else "COMPLIANT"

                res.append(
                    HourlyRecipeMismatchRow(
                        date=m_date,
                        hour_window=h_win,
                        machine_id=m_mach,
                        die_id=m_die,
                        total_shots=tot,
                        mismatched_shots=mismatched_shots,
                        mismatch_rate_pct=rate,
                        deviated_parameters_count=dev_count,
                        lower_mismatches=l_devs,
                        upper_mismatches=u_devs,
                        deviated_parameters=all_devs,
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
                    "status": str(p_status or "Normal"),
                    "shot_number": shot_no,
                },
                "prediction": {
                    "verdict": "DEFECT" if is_pred_defect else "OK",
                    "monitor_verdict": part_mv,
                    "params_out_of_range": part_oor,
                    "params_compared": part_comp,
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
                    "verdict": "DEFECT" if has_actual_defect else (p_status or "UNKNOWN").strip().upper(),
                    "defects": actual_defects or (["OK (Passed)"] if (p_status or "").strip().upper() == "OK" else []),
                },
                "parameters": params_dict,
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
) -> ReportPreviewResponse:
    """
    Get compiled JSON preview data for frontend UI viewing.
    Enforces a month-by-month (<=31 days) window and size guardrails so large queries cannot hang the UI.
    """
    available_months = fetch_available_report_months()
    prescribed = fetch_prescribed_parameters(
        die=die,
        machine=machine,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )

    is_valid, period_err = validate_report_period(period, start_date, end_date)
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
                preview_truncated=False,
                too_large=True,
                size_warning=period_err,
                available_months=available_months,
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
                preview_truncated=False,
                too_large=True,
                size_warning=(
                    f"Selection contains {matching_parts:,} parts, which exceeds the {REPORT_MAX_EXPORT_ROWS:,}-part "
                    "single-report limit and cannot be loaded safely. Please filter by Die, Machine, or a shorter date range."
                ),
                available_months=available_months,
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
        limit=limit,
        include_parameters=False,
    )
    accuracy = compute_prediction_accuracy(defect_records_all)
    hourly = compute_hourly_mismatches(defect_records_all)
    recipe_hourly = fetch_hourly_recipe_mismatches(
        client=client,
        machine=machine,
        die=die,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )

    ui_cap = int(limit) if limit is not None else REPORT_UI_PREVIEW_LIMIT
    total_matched = max(matching_parts, len(defect_records_all))
    preview_truncated = len(defect_records_all) > ui_cap
    preview_records = defect_records_all[:ui_cap] if preview_truncated else defect_records_all
    trunc_warning = (
        f"Loaded {total_matched:,} parts for this period. Browser table preview shows the latest {ui_cap:,} rows for responsiveness; "
        f"Prediction Accuracy, Hourly Mismatches, and Excel Export include all {total_matched:,} parts."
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
            preview_truncated=preview_truncated,
            too_large=False,
            size_warning=trunc_warning,
            available_months=available_months,
        ),
    )


def generate_report_excel_workbook(
    client: Optional[str] = "All",
    machine: Optional[str] = "All",
    die: Optional[str] = "All",
    period: str = "last_month",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: Optional[int] = None,
) -> io.BytesIO:
    """
    Generate the Excel workbook with EXACTLY the 4 requested sheets:
      1. Prescription history
      2. Predicted vs Actual
      3. Prediction Accuracy
      4. Hourly Mismatches
    Styled professionally matching RICO specifications.
    """
    is_valid, period_err = validate_report_period(period, start_date, end_date)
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
    if limit is None and matching_parts > REPORT_MAX_EXPORT_ROWS:
        raise ValueError(
            f"Selection contains {matching_parts:,} parts, exceeding the {REPORT_MAX_EXPORT_ROWS:,}-row Excel export limit. "
            "Please filter by Die, Machine, or choose a shorter date range."
        )

    prescribed_rows = fetch_prescribed_parameters(
        die=die,
        machine=machine,
        period=period,
        start_date=start_date,
        end_date=end_date,
    )
    defect_comparison_rows = fetch_part_defect_comparisons(
        die=die,
        machine=machine,
        client=client,
        period=period,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        include_parameters=True,
    )

    wb = openpyxl.Workbook()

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

    fill_id_header = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid") # Dark Navy Blue
    fill_presc_header = PatternFill(start_color="2E75B6", end_color="2E75B6", fill_type="solid") # Blue Accent
    fill_oor_header = PatternFill(start_color="B25900", end_color="B25900", fill_type="solid") # Amber / Orange Accent
    fill_pred_header = PatternFill(start_color="7030A0", end_color="7030A0", fill_type="solid") # Purple Accent
    fill_rec_header = PatternFill(start_color="C65911", end_color="C65911", fill_type="solid") # Rust / Amber
    fill_param_header = PatternFill(start_color="117A65", end_color="117A65", fill_type="solid") # Dark Teal (IoT Actual Parameters)
    fill_zebra = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")

    font_top_header = Font(name=font_family, size=11, bold=True, color="FFFFFF")
    font_sub_header = Font(name=font_family, size=9, bold=True, color="FFFFFF")
    font_data = Font(name=font_family, size=9)
    font_data_bold = Font(name=font_family, size=9, bold=True)
    align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    align_left = Alignment(horizontal="left", vertical="center")

    # =========================================================================
    # SHEET 1: Prescription history
    # =========================================================================
    ws1 = wb.active
    ws1.title = "Prescription history"
    ws1.views.sheetView[0].showGridLines = True

    # Tier 1 Header: Groupings
    ws1.merge_cells("A1:D1")
    ws1["A1"] = "Identification"
    ws1["A1"].fill = fill_id_header
    ws1["A1"].font = font_top_header
    ws1["A1"].alignment = align_center

    total_param_cols = len(REPORT_PARAMETERS) * 3
    end_col_letter = get_column_letter(4 + total_param_cols)
    ws1.merge_cells(f"E1:{end_col_letter}1")
    ws1["E1"] = "Prescribed Parameters"
    ws1["E1"].fill = fill_presc_header
    ws1["E1"].font = font_top_header
    ws1["E1"].alignment = align_center

    # Tier 2 Header: Column Names
    headers_tier2 = ["Machine ID", "Die ID", "Prescription ID", "Date Provided"]
    for p_name, _ in REPORT_PARAMETERS:
        headers_tier2.extend([f"{p_name} - Min", f"{p_name} - Mean", f"{p_name} - Max"])

    for col_idx, h_text in enumerate(headers_tier2, 1):
        cell = ws1.cell(row=2, column=col_idx, value=h_text)
        cell.font = font_sub_header
        cell.fill = fill_id_header if col_idx <= 4 else fill_presc_header
        cell.alignment = align_center
        cell.border = header_border

    # Data Rows
    current_row = 3
    for r in prescribed_rows:
        row_values = [r.machine_id, r.die_id, r.prescription_id, r.date_provided]
        for p_name, _ in REPORT_PARAMETERS:
            p_val = r.parameters.get(p_name, ParameterMinMeanMax())
            row_values.extend([p_val.min, p_val.mean, p_val.max])

        for col_idx, val in enumerate(row_values, 1):
            cell = ws1.cell(row=current_row, column=col_idx, value=val)
            cell.font = font_data_bold if col_idx in [1, 2, 3] else font_data
            cell.alignment = align_left if col_idx <= 4 else align_center
            cell.border = thin_border
            if current_row % 2 == 0:
                cell.fill = fill_zebra
        current_row += 1

    # Footnote
    fn_cell = ws1.cell(row=current_row + 1, column=1, value="Responsible: Neuriot labs")
    fn_cell.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    # Column Widths
    for c_idx in range(1, len(headers_tier2) + 1):
        col_letter = get_column_letter(c_idx)
        ws1.column_dimensions[col_letter].width = 18 if c_idx <= 4 else 14

    # =========================================================================
    # SHEET 2: Predicted vs Actual
    # =========================================================================
    ws2 = wb.create_sheet(title="Predicted vs Actual")
    ws2.views.sheetView[0].showGridLines = True

    # Tier 1 Header
    ws2.merge_cells("A1:J1")
    ws2["A1"] = "Identification"
    ws2["A1"].fill = fill_id_header
    ws2["A1"].font = font_top_header
    ws2["A1"].alignment = align_center

    ws2.merge_cells("K1:M1")
    ws2["K1"] = "Parameter Health (OOR)"
    ws2["K1"].fill = fill_oor_header
    ws2["K1"].font = font_top_header
    ws2["K1"].alignment = align_center

    ws2.merge_cells("N1:T1")
    ws2["N1"] = "Predicted (Defects)"
    ws2["N1"].fill = fill_pred_header
    ws2["N1"].font = font_top_header
    ws2["N1"].alignment = align_center

    ws2.merge_cells("U1:AB1")
    ws2["U1"] = "Recorded (Defects)"
    ws2["U1"].fill = fill_rec_header
    ws2["U1"].font = font_top_header
    ws2["U1"].alignment = align_center

    # Actual 23 Operating Parameters
    total_param_len = len(REPORT_PARAMETERS)
    param_start_col = 29
    param_end_col = param_start_col + total_param_len - 1
    param_start_letter = get_column_letter(param_start_col)
    param_end_letter = get_column_letter(param_end_col)
    ws2.merge_cells(f"{param_start_letter}1:{param_end_letter}1")
    ws2[f"{param_start_letter}1"] = "Actual Operating Parameters (Recorded in IoT)"
    ws2[f"{param_start_letter}1"].fill = fill_param_header
    ws2[f"{param_start_letter}1"].font = font_top_header
    ws2[f"{param_start_letter}1"].alignment = align_center

    # Tier 2 Header
    headers_defect_comparison = [
        "Source",
        "Today's Date",
        "Machine ID",
        "Die ID",
        "Manufactured Date",
        "Manufactured Time",
        "Part Serial",
        "Customer QR",
        "Status",
        "Prescription ID",
        # Parameter Health (OOR)
        "Monitor Verdict",
        "OOR / Compared",
        "OOR Status (≥4 Rule)",
        # Predicted
        "OK",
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
        # Actual 23 Operating Parameters
        *[p_name for p_name, _ in REPORT_PARAMETERS],
    ]

    for col_idx, h_text in enumerate(headers_defect_comparison, 1):
        cell = ws2.cell(row=2, column=col_idx, value=h_text)
        cell.font = font_sub_header
        if col_idx <= 10:
            cell.fill = fill_id_header
        elif col_idx <= 13:
            cell.fill = fill_oor_header
        elif col_idx <= 20:
            cell.fill = fill_pred_header
        elif col_idx <= 28:
            cell.fill = fill_rec_header
        else:
            cell.fill = fill_param_header
        cell.alignment = align_center
        cell.border = header_border

    # Data Rows
    current_row = 3
    for b in defect_comparison_rows:
        is_part_scanned = str(b.predicted.ok).strip().upper() != "NOT SCANNED" and (
            (b.params_compared or 0) > 0 or bool(b.monitor_verdict)
        )
        if not is_part_scanned:
            oor_status_str = "NOT SCANNED (Missing Telemetry)"
            oor_compared_str = "Not Scanned"
            monitor_str = "NOT SCANNED"
        else:
            oor_status_str = (
                f"≥4 OOR ({b.params_out_of_range} out of range)"
                if (b.params_out_of_range or 0) >= 4
                else f"<4 OOR ({b.params_out_of_range} out of range)"
            )
            oor_compared_str = f"{b.params_out_of_range} / {b.params_compared}" if b.params_compared else str(b.params_out_of_range)
            monitor_str = b.monitor_verdict or "-"
        row_vals = [
            b.source,
            b.today_date,
            b.machine_id,
            b.die_id,
            b.manufactured_date,
            b.manufactured_time,
            b.part_serial,
            b.customer_qr,
            b.status or "-",
            b.prescription_id,
            # Parameter Health
            monitor_str,
            oor_compared_str,
            oor_status_str,
            # Predicted
            b.predicted.ok,
            b.predicted.blow_hole,
            b.predicted.non_filling,
            b.predicted.porosity,
            b.predicted.shrinkage,
            b.predicted.chip_off,
            b.predicted.crack,
            # Recorded
            b.recorded.ok,
            b.recorded.blow_hole,
            b.recorded.non_filling,
            b.recorded.porosity,
            b.recorded.shrinkage,
            b.recorded.chip_off,
            b.recorded.crack,
            b.recorded.other,
            # Actual 23 Operating Parameters
            *[b.parameters.get(p_name, "-") for p_name, _ in REPORT_PARAMETERS],
        ]

        for col_idx, val in enumerate(row_vals, 1):
            cell = ws2.cell(row=current_row, column=col_idx, value=val)
            cell.font = font_data_bold if col_idx in [4, 7, 9, 11, 14, 21] else font_data
            cell.alignment = align_center
            cell.border = thin_border
            if current_row % 2 == 0:
                cell.fill = fill_zebra
        current_row += 1

    # Footnote
    fn_cell2 = ws2.cell(row=current_row + 1, column=1, value="Responsible: Neuriot labs")
    fn_cell2.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    # Column Widths for Sheet 2 (Predicted vs Actual)
    col_widths_s2 = {
        1: 16,   # Source ("Neuriot labs")
        2: 14,   # Today's Date
        3: 16,   # Machine ID
        4: 10,   # Die ID
        5: 18,   # Manufactured Date
        6: 16,   # Manufactured Time
        7: 20,   # Part Serial
        8: 24,   # Customer QR
        9: 16,   # Status (Traceability)
        10: 18,  # Prescription ID
        11: 16,  # Monitor Verdict
        12: 18,  # OOR / Compared
        13: 26,  # OOR Status (≥4 Rule)
        14: 12,  # OK (Predicted)
        15: 14,  # Blow Hole
        16: 14,  # Non-filling
        17: 14,  # Porosity
        18: 14,  # Shrinkage
        19: 14,  # Chip-off
        20: 14,  # Crack
        21: 12,  # OK (Recorded)
        22: 14,  # Blow Hole
        23: 14,  # Non-filling
        24: 14,  # Porosity
        25: 14,  # Shrinkage
        26: 14,  # Chip-off
        27: 14,  # Crack
        28: 12,  # Other
    }
    # Add widths for all 23 Operating Parameters (columns 29 to 51)
    for c_idx in range(29, 29 + len(REPORT_PARAMETERS)):
        col_widths_s2[c_idx] = 16

    for c_idx, w in col_widths_s2.items():
        ws2.column_dimensions[get_column_letter(c_idx)].width = w

    # =========================================================================
    # SHEET 3: Prediction Accuracy
    # =========================================================================
    ws3 = wb.create_sheet(title="Prediction Accuracy")
    ws3.views.sheetView[0].showGridLines = True

    accuracy_report = compute_prediction_accuracy(defect_comparison_rows)

    fill_gain = PatternFill(start_color="E2F0D9", end_color="E2F0D9", fill_type="solid")  # Soft green
    font_gain = Font(name=font_family, size=9, bold=True, color="385723")
    fill_loss = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")  # Soft orange/red
    font_loss = Font(name=font_family, size=9, bold=True, color="C65911")
    fill_metric_kpi = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    font_kpi_val = Font(name=font_family, size=11, bold=True, color="1F4E79")

    # Banner Title
    ws3.merge_cells("A1:L1")
    ws3["A1"] = "NEURIOT LABS - PREDICTION ACCURACY REPORT"
    ws3["A1"].fill = fill_id_header
    ws3["A1"].font = font_top_header
    ws3["A1"].alignment = align_center

    ws3.merge_cells("A2:L2")
    unscanned_note = f" | Unscanned Skipped: {accuracy_report.unscanned_count}" if accuracy_report.unscanned_count else ""
    ws3["A2"] = (
        f"Die: {die or 'All'} | Machine: {machine or 'All'} | Period: {period.upper()} | "
        f"Target: 6 Defect Types (Dual Gate: Prob > 60% & OOR >= 4 | Evaluated after 3 days){unscanned_note}"
    )
    ws3["A2"].fill = PatternFill(start_color="203764", end_color="203764", fill_type="solid")
    ws3["A2"].font = Font(name=font_family, size=9, italic=True, color="D9E1F2")
    ws3["A2"].alignment = align_center

    # KPI Summary Cards Block (Rows 4-5) - spans all 12 columns (3 cols each)
    kpis = [
        ("Overall Prediction Accuracy", f"{accuracy_report.overall_accuracy_pct}%", "A4:C4", "A5:C5"),
        ("OK vs Prediction Accuracy", f"{accuracy_report.ok_accuracy_pct}%", "D4:F4", "D5:F5"),
        ("NG vs Prediction Accuracy", f"{accuracy_report.ng_accuracy_pct}%", "G4:I4", "G5:I5"),
        ("Defect Gains / Sample", f"{accuracy_report.total_gains} of {accuracy_report.sample_size}", "J4:L4", "J5:L5"),
    ]
    for label, val, lbl_range, val_range in kpis:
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

    # Table 1: Defect Category Breakdown
    ws3.merge_cells("A7:E7")
    ws3["A7"] = "Defect Type Breakdown (Target 6 Defects)"
    ws3["A7"].fill = fill_presc_header
    ws3["A7"].font = font_top_header
    ws3["A7"].alignment = align_center

    breakdown_headers = [
        "Defect Type",
        "Predicted Sample",
        "Confirmed (Gains)",
        "False Alarms (Losses)",
        "Accuracy Rate (%)",
    ]
    for col_idx, h in enumerate(breakdown_headers, 1):
        cell = ws3.cell(row=8, column=col_idx, value=h)
        cell.font = font_sub_header
        cell.fill = fill_id_header
        cell.alignment = align_center
        cell.border = header_border

    r_idx = 9
    for item in accuracy_report.breakdown:
        ws3.cell(row=r_idx, column=1, value=item.defect_type).alignment = align_left
        ws3.cell(row=r_idx, column=2, value=item.predicted_count).alignment = align_center
        ws3.cell(row=r_idx, column=3, value=item.gains).alignment = align_center
        ws3.cell(row=r_idx, column=4, value=item.losses).alignment = align_center
        ws3.cell(row=r_idx, column=5, value=f"{item.accuracy_pct}%").alignment = align_center

        for c in range(1, 6):
            cell = ws3.cell(row=r_idx, column=c)
            cell.font = font_data_bold if c in [1, 5] else font_data
            cell.border = thin_border
            if r_idx % 2 == 0:
                cell.fill = fill_zebra
        r_idx += 1

    # Total row for Breakdown
    ws3.cell(row=r_idx, column=1, value="Total / Overall").alignment = align_left
    ws3.cell(row=r_idx, column=2, value=accuracy_report.sample_size).alignment = align_center
    ws3.cell(row=r_idx, column=3, value=accuracy_report.total_gains).alignment = align_center
    ws3.cell(row=r_idx, column=4, value=accuracy_report.total_losses).alignment = align_center
    ws3.cell(row=r_idx, column=5, value=f"{accuracy_report.overall_accuracy_pct}%").alignment = align_center
    for c in range(1, 6):
        cell = ws3.cell(row=r_idx, column=c)
        cell.font = font_data_bold
        cell.fill = fill_metric_kpi
        cell.border = header_border
    r_idx += 2

    # Table 2: Part-Level Gain / Loss Audit Log
    ws3.merge_cells(f"A{r_idx}:L{r_idx}")
    ws3[f"A{r_idx}"] = "Predicted Defects Audit Log (Gains & Losses Detail)"
    ws3[f"A{r_idx}"].fill = fill_pred_header
    ws3[f"A{r_idx}"].font = font_top_header
    ws3[f"A{r_idx}"].alignment = align_center
    r_idx += 1

    audit_headers = [
        "Part Serial",
        "Customer QR",
        "Status",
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

    for row_item in accuracy_report.audit_rows:
        ws3.cell(row=r_idx, column=1, value=row_item.part_serial).alignment = align_center
        ws3.cell(row=r_idx, column=2, value=row_item.customer_qr).alignment = align_center
        ws3.cell(row=r_idx, column=3, value=row_item.status or "-").alignment = align_center
        ws3.cell(row=r_idx, column=4, value=row_item.prescription_id).alignment = align_center
        ws3.cell(row=r_idx, column=5, value=row_item.machine_id).alignment = align_center
        ws3.cell(row=r_idx, column=6, value=row_item.die_id).alignment = align_center
        ws3.cell(row=r_idx, column=7, value=row_item.manufactured_date).alignment = align_center
        ws3.cell(row=r_idx, column=8, value=row_item.manufactured_time).alignment = align_center
        ws3.cell(row=r_idx, column=9, value=row_item.defect_type).alignment = align_left
        ws3.cell(row=r_idx, column=10, value=row_item.predicted_label).alignment = align_center
        ws3.cell(row=r_idx, column=11, value=row_item.recorded_label).alignment = align_center

        outcome_cell = ws3.cell(row=r_idx, column=12, value=row_item.outcome)
        outcome_cell.alignment = align_center
        if row_item.outcome == "GAIN":
            outcome_cell.fill = fill_gain
            outcome_cell.font = font_gain
        else:
            outcome_cell.fill = fill_loss
            outcome_cell.font = font_loss

        for c in range(1, 12):
            cell = ws3.cell(row=r_idx, column=c)
            cell.font = font_data_bold if c in [1, 9] else font_data
            cell.border = thin_border
            if r_idx % 2 == 0:
                cell.fill = fill_zebra
        outcome_cell.border = thin_border
        r_idx += 1

    # Footnote
    fn_cell3 = ws3.cell(row=r_idx + 1, column=1, value="Responsible: Neuriot labs")
    fn_cell3.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")
    fn_note = ws3.cell(
        row=r_idx + 2,
        column=1,
        value="Domain note: Total sample includes predicted defects across 6 categories. Non-defects that became defects are omitted. Parts evaluated after 3 days of shop floor inspection.",
    )
    fn_note.font = Font(name=font_family, size=8, italic=True, color="777777")

    # Column Widths for Sheet 3 (Prediction Accuracy)
    col_widths_s3 = {
        1: 20,   # Part Serial
        2: 24,   # Customer QR
        3: 16,   # Status (Traceability)
        4: 18,   # Prescription ID
        5: 16,   # Machine ID
        6: 12,   # Die ID
        7: 18,   # Manufactured Date
        8: 16,   # Manufactured Time
        9: 18,   # Defect Type
        10: 18,  # Predicted Flag
        11: 18,  # Actual Recorded
        12: 16,  # Outcome (GAIN / LOSS)
    }
    for c_idx, w in col_widths_s3.items():
        ws3.column_dimensions[get_column_letter(c_idx)].width = w

    # =========================================================================
    # SHEET 4: Hourly Parameter Mismatches (Dual Audit: Recipe & Process)
    # =========================================================================
    ws4 = wb.create_sheet(title="Hourly Mismatches")
    ws4.views.sheetView[0].showGridLines = True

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

    fill_recipe_header = PatternFill(start_color="4A235A", end_color="4A235A", fill_type="solid")  # Deep Purple
    fill_recipe_sub = PatternFill(start_color="2C1838", end_color="2C1838", fill_type="solid")
    fill_compliant = PatternFill(start_color="E2F0D9", end_color="E2F0D9", fill_type="solid")  # Soft green
    fill_deviation = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")  # Soft red/amber

    # Top Master Banner
    ws4.merge_cells("A1:J1")
    ws4["A1"] = "HOURLY PARAMETER MISMATCH REPORT (DUAL AUDIT: RECIPE & PROCESS)"
    ws4["A1"].fill = fill_id_header
    ws4["A1"].font = font_top_header
    ws4["A1"].alignment = align_center

    ws4.merge_cells("A2:J2")
    ws4["A2"] = (
        f"Die: {die or 'All'} | Machine: {machine or 'All'} | Period: {period.upper()} | "
        f"Hourly Time-Stamped Shift Audit (IST) • Neuriot labs"
    )
    ws4["A2"].fill = PatternFill(start_color="203764", end_color="203764", fill_type="solid")
    ws4["A2"].font = Font(name=font_family, size=9, italic=True, color="D9E1F2")
    ws4["A2"].alignment = align_center

    # ─── SECTION 1: RECIPE COMPLIANCE (SUGGESTED VS SET) ─────────────────
    ws4.merge_cells("A4:K4")
    ws4["A4"] = "SECTION 1: RECIPE COMPLIANCE (SUGGESTED PRESCRIPTION VS. MACHINE SETPOINTS)"
    ws4["A4"].fill = fill_recipe_header
    ws4["A4"].font = font_top_header
    ws4["A4"].alignment = align_center

    ws4.merge_cells("A5:K5")
    ws4["A5"] = "Shift Audit: Tracks when operator machine console setpoints deviated from Neuriot AI calibrated recipe"
    ws4["A5"].fill = fill_recipe_sub
    ws4["A5"].font = Font(name=font_family, size=9, italic=True, color="E8DAEF")
    ws4["A5"].alignment = align_center

    headers_sec1 = [
        "Manufactured Date",
        "Hour Window (IST)",
        "Machine ID",
        "Die ID",
        "Total Shots",
        "Deviated Shots",
        "Deviation Rate %",
        "Deviated Params",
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
        ws4.merge_cells(f"A{r_idx4}:K{r_idx4}")
        cell_empty = ws4[f"A{r_idx4}"]
        cell_empty.value = "No recipe deviation records found for this selection."
        cell_empty.font = font_sub_header
        cell_empty.alignment = align_center
        r_idx4 += 1
    else:
        for rhr in recipe_hourly_rows:
            lower_text = "; ".join(rhr.lower_mismatches) if rhr.lower_mismatches else "— (All in tolerance)"
            upper_text = "; ".join(rhr.upper_mismatches) if rhr.upper_mismatches else "— (All in tolerance)"
            row_vals_sec1 = [
                rhr.date,
                rhr.hour_window,
                rhr.machine_id,
                rhr.die_id,
                rhr.total_shots,
                rhr.mismatched_shots,
                f"{rhr.mismatch_rate_pct}%",
                rhr.deviated_parameters_count,
                lower_text,
                upper_text,
                rhr.status,
            ]
            for c_idx, val in enumerate(row_vals_sec1, 1):
                cell = ws4.cell(row=r_idx4, column=c_idx, value=val)
                cell.font = font_data_bold if c_idx in [5, 6, 7, 8, 11] else font_data
                cell.alignment = align_left if c_idx in [9, 10] else align_center
                cell.border = thin_border
                if c_idx == 11:
                    cell.fill = fill_compliant if rhr.status == "COMPLIANT" else fill_deviation
                elif r_idx4 % 2 == 0:
                    cell.fill = fill_zebra
            r_idx4 += 1

    r_idx4 += 2  # Spacing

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

    # Footnote
    fn_cell4 = ws4.cell(row=r_idx4 + 1, column=1, value="Responsible: Neuriot labs")
    fn_cell4.font = Font(name=font_family, size=9, italic=True, bold=True, color="555555")

    col_widths_s4 = {
        1: 18,  # Manufactured Date
        2: 20,  # Hour Window (IST)
        3: 16,  # Machine ID
        4: 12,  # Die ID
        5: 14,  # Total Shots
        6: 28,  # Deviated / Out of range Shots
        7: 18,  # Mismatch / Deviation Rate %
        8: 18,  # Deviated Params / Recorded Rejections
        9: 45,  # Lower Limit Mismatches
        10: 45, # Upper Limit Mismatches
        11: 24, # Status
    }
    for c_idx, w in col_widths_s4.items():
        ws4.column_dimensions[get_column_letter(c_idx)].width = w

    # Output to in-memory bytes stream
    excel_stream = io.BytesIO()
    wb.save(excel_stream)
    excel_stream.seek(0)
    return excel_stream

