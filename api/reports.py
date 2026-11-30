"""
API router for Quality & Prescription Report Generation and Export.
Completely decoupled from existing dashboard and calibration routes.
"""
from datetime import datetime
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from services.report_service import (
    ReportPreviewResponse,
    generate_report_excel_workbook,
    get_report_preview_data,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/reports",
    tags=["Reports & Export"],
)


def _clean_str(val: Any, default: str = "All") -> str:
    if val is None:
        return default
    if hasattr(val, "default"):
        d = getattr(val, "default")
        return str(d) if d is not ... and d is not None else default
    return str(val)


def _clean_opt(val: Any) -> Optional[str]:
    if val is None:
        return None
    if hasattr(val, "default"):
        d = getattr(val, "default")
        return str(d) if d is not ... and d is not None else None
    return str(val)


@router.get("/preview", response_model=ReportPreviewResponse)
def get_report_preview(
    client: str = Query("All", description="Target client name or 'All'"),
    machine: str = Query("All", description="Target machine name/id or 'All'"),
    die: str = Query("All", description="Target die name (e.g. S17) or 'All'"),
    period: str = Query("all", description="Period filter: all, today, last_7_days, last_month, ytd, custom"),
    start_date: Optional[str] = Query(None, description="Custom period start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="Custom period end date (YYYY-MM-DD)"),
    limit: Optional[int] = Query(None, ge=1, description="Max parts to preview (default: all matching rows, no limit)"),
):
    """
    Get paginated/structured report preview data (JSON) for tabular UI viewing.
    Contains 'Prescription history', 'Predicted vs Actual', and 'Prediction Accuracy' datasets.
    """
    c = _clean_str(client, "All")
    m = _clean_str(machine, "All")
    d = _clean_str(die, "All")
    p = _clean_str(period, "all")
    s = _clean_opt(start_date)
    e = _clean_opt(end_date)

    try:
        data = get_report_preview_data(
            client=c,
            machine=m,
            die=d,
            period=p,
            start_date=s,
            end_date=e,
            limit=limit,
        )
        return data
    except Exception as exc:
        logger.exception("[/api/reports/preview] Failed to assemble preview: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate report preview: {str(exc)}",
        ) from exc


@router.get("/export")
def export_report_excel(
    client: str = Query("All", description="Target client name or 'All'"),
    machine: str = Query("All", description="Target machine name/id or 'All'"),
    die: str = Query("All", description="Target die name or 'All'"),
    period: str = Query("all", description="Period filter: all, today, last_7_days, last_month, ytd, custom"),
    start_date: Optional[str] = Query(None, description="Custom period start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="Custom period end date (YYYY-MM-DD)"),
    limit: Optional[int] = Query(None, ge=1, description="Max parts to export (default: all matching rows)"),
):
    """
    Generate and stream a production-grade 3-sheet Excel spreadsheet (.xlsx):
      - Sheet 1: 'Prescription history'
          * Machine ID, Die ID, Prescription ID, Date Provided
          * Min, Mean, Max for each calibrated casting parameter (Velocity, Pressures, Positions, Temperatures)
      - Sheet 2: 'Predicted vs Actual'
          * Identification: Source, Today's Date, Machine ID, Die ID, Mfg Date, Mfg Time, Part Serial, Customer QR, Status (Traceability), Prescription ID
          * Parameter Health: Monitor Verdict, OOR / Compared, OOR Status (≥4 Rule)
          * Predicted (Defects): Dual-gate verdict (Prob > 60% AND OOR >= 4), Blow Hole, Non-filling, Porosity, Shrinkage, Chip-off, Crack
          * Recorded (Defects): Shop-floor inspection records (OK, Blow Hole, Non-filling, Porosity, Shrinkage, Chip-off, Crack, Other)
      - Sheet 3: 'Prediction Accuracy'
          * Summary KPI Cards (Overall Accuracy %, Total Sample, Gains, Losses)
          * Defect Type Breakdown Table with accuracy rates per defect category
          * Detailed Part-Level Audit Log detailing serial, customer QR, status, predicted vs recorded labels, and GAIN/LOSS outcome
    """
    c = _clean_str(client, "All")
    m = _clean_str(machine, "All")
    d = _clean_str(die, "All")
    p = _clean_str(period, "all")
    s = _clean_opt(start_date)
    e = _clean_opt(end_date)

    try:
        excel_stream = generate_report_excel_workbook(
            client=c,
            machine=m,
            die=d,
            period=p,
            start_date=s,
            end_date=e,
            limit=limit,
        )

        date_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_die = d if d and d != "All" else "Summary"
        filename = f"RICO_Quality_Report_{safe_die}_{date_tag}.xlsx"

        return StreamingResponse(
            excel_stream,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except Exception as exc:
        logger.exception("[/api/reports/export] Failed to generate Excel report: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to export Excel report: {str(exc)}",
        ) from exc


@router.get("/part-lookup")
def get_part_dossier(
    query: str = Query(..., min_length=1, description="Part serial or customer QR to search across entire DB"),
):
    """
    Search for a specific part across the entire database by Part Serial or QR.
    Returns complete prediction results, plant inspection rejections, and all 23 parameters.
    """
    try:
        from services.report_service import lookup_part_dossier
        res = lookup_part_dossier(query)
        if not res.get("found"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=res.get("message", "Part not found"),
            )
        return res
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[/api/reports/part-lookup] Lookup failed for query=%s: %s", query, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Part lookup failed: {str(exc)}",
        ) from exc


@router.get("/mismatched-parameters/hourly")
def get_hourly_mismatched_report(
    client: str = Query("All", description="Target client name or 'All'"),
    machine: str = Query("All", description="Target machine name/id or 'All'"),
    die: str = Query("All", description="Target die name or 'All'"),
    period: str = Query("all", description="Period filter: all, today, last_7_days, last_month, ytd, custom"),
    start_date: Optional[str] = Query(None, description="Custom period start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="Custom period end date (YYYY-MM-DD)"),
    limit: Optional[int] = Query(None, ge=1, description="Max parts to evaluate"),
    view: str = Query("process", description="Report view: 'recipe' (Suggested vs Set) or 'process' (Actual vs Tolerance)"),
):
    """
    Get time-stamped hourly aggregated report of mismatched/out-of-range parameters.
    Supports both 'process' (physical shot drift) and 'recipe' (operator setpoints vs suggested prescription).
    """
    c = _clean_str(client, "All")
    m = _clean_str(machine, "All")
    d = _clean_str(die, "All")
    p = _clean_str(period, "all")
    s = _clean_opt(start_date)
    e = _clean_opt(end_date)
    try:
        from services.report_service import (
            fetch_part_defect_comparisons,
            compute_hourly_mismatches,
            fetch_hourly_recipe_mismatches,
        )

        if view == "recipe":
            return fetch_hourly_recipe_mismatches(
                client=c, machine=m, die=d, period=p, start_date=s, end_date=e, limit=limit
            )

        records = fetch_part_defect_comparisons(
            die=d, machine=m, client=c, period=p, start_date=s, end_date=e, limit=limit
        )
        return compute_hourly_mismatches(records)
    except Exception as exc:
        logger.exception("[/api/reports/mismatched-parameters/hourly] Failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate hourly mismatch report: {str(exc)}",
        ) from exc


@router.get("/mismatched-parameters/recipe-hourly")
def get_hourly_recipe_mismatched_report(
    client: str = Query("All", description="Target client name or 'All'"),
    machine: str = Query("All", description="Target machine name/id or 'All'"),
    die: str = Query("All", description="Target die name or 'All'"),
    period: str = Query("all", description="Period filter: all, today, last_7_days, last_month, ytd, custom"),
    start_date: Optional[str] = Query(None, description="Custom period start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="Custom period end date (YYYY-MM-DD)"),
    limit: Optional[int] = Query(None, ge=1, description="Max parts to evaluate"),
):
    """
    Get time-stamped hourly report of operator machine setpoint deviations vs AI suggested prescriptions.
    """
    c = _clean_str(client, "All")
    m = _clean_str(machine, "All")
    d = _clean_str(die, "All")
    p = _clean_str(period, "all")
    s = _clean_opt(start_date)
    e = _clean_opt(end_date)
    try:
        from services.report_service import fetch_hourly_recipe_mismatches
        return fetch_hourly_recipe_mismatches(
            client=c, machine=m, die=d, period=p, start_date=s, end_date=e, limit=limit
        )
    except Exception as exc:
        logger.exception("[/api/reports/mismatched-parameters/recipe-hourly] Failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate recipe mismatch report: {str(exc)}",
        ) from exc

