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
    REPORT_DEFAULT_PAGE_SIZE,
    ReportPreviewResponse,
    fetch_available_report_months,
    generate_report_csv_stream,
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


def _clean_int(val: Any) -> Optional[int]:
    if val is None:
        return None
    if hasattr(val, "default"):
        d = getattr(val, "default")
        return int(d) if d is not ... and d is not None else None
    return int(val)


@router.get("/months")
def get_available_months():
    """Return available YYYY-MM production months for month-by-month report selection."""
    return {"months": [m.model_dump() for m in fetch_available_report_months()]}


@router.get("/preview", response_model=ReportPreviewResponse)
def get_report_preview(
    client: str = Query("All", description="Target client name or 'All'"),
    machine: str = Query("All", description="Target machine name/id or 'All'"),
    die: str = Query("All", description="Target die name (e.g. S17) or 'All'"),
    period: str = Query("last_month", description="Period filter: YYYY-MM, today, last_7_days, last_month, custom (<=31 days)"),
    start_date: Optional[str] = Query(None, description="Custom period start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="Custom period end date (YYYY-MM-DD)"),
    limit: Optional[int] = Query(None, ge=1, description="Max parts to preview in table"),
    search: Optional[str] = Query(None, description="Full-period search across serial, QR, status, prescription, die"),
    recorded_status: str = Query("ALL", description="ALL | OK | DEFECT | IN_PROGRESS | PENDING | OVERDUE | PRELIMINARY_DEFECT | UNKNOWN"),
    predicted_status: str = Query("ALL", description="ALL | OK | DEFECT | NOT_SCANNED"),
    defect_category: str = Query("ALL", description="ALL | blow_hole | non_filling | porosity | shrinkage | chip_off | crack | other"),
    page: int = Query(1, ge=1, description="1-based page number for full-period table preview"),
    page_size: int = Query(REPORT_DEFAULT_PAGE_SIZE, ge=1, le=2000, description="Rows per page"),
    include_full_history: bool = Query(False, description="Include full prescription history across all dates"),
):
    """
    Get paginated/structured report preview data (JSON) for tabular UI viewing.
    Filters and search run across the COMPLETE selected period before paginating.
    """
    c = _clean_str(client, "All")
    m = _clean_str(machine, "All")
    d = _clean_str(die, "All")
    p = _clean_str(period, "last_month")
    s = _clean_opt(start_date)
    e = _clean_opt(end_date)
    lim = _clean_int(limit)
    q = _clean_opt(search)
    rec_st = _clean_str(recorded_status, "ALL")
    pred_st = _clean_str(predicted_status, "ALL")
    def_cat = _clean_str(defect_category, "ALL")
    pg = _clean_int(page) or 1
    pg_sz = _clean_int(page_size) or REPORT_DEFAULT_PAGE_SIZE
    full_hist = bool(include_full_history) if not hasattr(include_full_history, "default") else bool(include_full_history.default)

    try:
        data = get_report_preview_data(
            client=c,
            machine=m,
            die=d,
            period=p,
            start_date=s,
            end_date=e,
            limit=lim,
            search=q,
            recorded_status=rec_st,
            predicted_status=pred_st,
            defect_category=def_cat,
            page=pg,
            page_size=pg_sz,
            include_full_history=full_hist,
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
    period: str = Query("last_month", description="Period filter: all, ytd, YYYY-MM, today, last_7_days, last_month, custom"),
    start_date: Optional[str] = Query(None, description="Custom period start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="Custom period end date (YYYY-MM-DD)"),
    limit: Optional[int] = Query(None, ge=1, description="Max parts to export"),
    format: str = Query("xlsx", description="Export format: 'xlsx' (4-sheet workbook) or 'csv' (streaming part-wise CSV)"),
    include_full_history: bool = Query(True, description="Include complete prescription history in Sheet 1"),
    search: Optional[str] = Query(None, description="Optional search filter"),
    recorded_status: str = Query("ALL", description="Optional recorded status filter"),
    predicted_status: str = Query("ALL", description="Optional predicted status filter"),
    defect_category: str = Query("ALL", description="Optional defect category filter"),
):
    """
    Generate and stream either a 4-sheet Excel workbook (.xlsx) or an unlimited
    part-wise CSV (.csv), supporting multi-month and complete-history exports.
    """
    c = _clean_str(client, "All")
    m = _clean_str(machine, "All")
    d = _clean_str(die, "All")
    p = _clean_str(period, "last_month")
    s = _clean_opt(start_date)
    e = _clean_opt(end_date)
    lim = _clean_int(limit)
    fmt = _clean_str(format, "xlsx").strip().lower()
    full_hist = bool(include_full_history) if not hasattr(include_full_history, "default") else bool(include_full_history.default)
    q = _clean_opt(search)
    rec_st = _clean_str(recorded_status, "ALL")
    pred_st = _clean_str(predicted_status, "ALL")
    def_cat = _clean_str(defect_category, "ALL")

    try:
        date_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_die = d if d and d != "All" else "Summary"

        if fmt == "csv":
            csv_stream = generate_report_csv_stream(
                client=c,
                machine=m,
                die=d,
                period=p,
                start_date=s,
                end_date=e,
                limit=lim,
                recorded_status=rec_st,
                predicted_status=pred_st,
                defect_category=def_cat,
                search=q,
            )
            filename = f"RICO_Part_Data_{safe_die}_{date_tag}.csv"
            return StreamingResponse(
                csv_stream,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Access-Control-Expose-Headers": "Content-Disposition",
                },
            )

        excel_stream = generate_report_excel_workbook(
            client=c,
            machine=m,
            die=d,
            period=p,
            start_date=s,
            end_date=e,
            limit=lim,
            include_full_history=full_hist,
            recorded_status=rec_st,
            predicted_status=pred_st,
            defect_category=def_cat,
            search=q,
        )

        filename = f"RICO_Quality_Report_{safe_die}_{date_tag}.xlsx"

        return StreamingResponse(
            excel_stream,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except ValueError as val_exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(val_exc),
        ) from val_exc
    except Exception as exc:
        logger.exception("[/api/reports/export] Failed to generate report: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to export report: {str(exc)}",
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

