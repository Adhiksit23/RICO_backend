"""Unit tests for RICO report-level fulfillment features in services.report_service."""

import csv
from datetime import datetime, timedelta, timezone
import io
import unittest
from unittest.mock import MagicMock, patch

import openpyxl

from services import report_service as rs


def _make_part_row(
    serial: str = "P001",
    qr: str = "QR001",
    status: str = "OK",
    inspection_state: str = "CONFIRMED_OK",
    pred_ok: str = "OK",
    rec_ok: str = "OK",
    pred_defects: dict | None = None,
    rec_defects: dict | None = None,
    oor_count: int = 8,
    compared: int = 23,
    monitor_verdict: str = "FAIL",
    max_cal_pct: float = 35.0,
    max_raw_pct: float = 96.3,
    prescription_id: str = "76",
    mfg_date: str = "2026-02-10",
    mfg_time: str = "10:15:00",
) -> rs.PartDefectComparisonRow:
    pred_map = rs.DefectPredictionMap(ok=pred_ok, **(pred_defects or {}))
    rec_map = rs.DefectRecordedMap(ok=rec_ok, **(rec_defects or {}))
    return rs.PartDefectComparisonRow(
        today_date="2026-02-15",
        machine_id="UBE 850T-2",
        die_id="S17",
        manufactured_date=mfg_date,
        manufactured_time=mfg_time,
        part_serial=serial,
        customer_qr=qr,
        status=status,
        inspection_state=inspection_state,
        prescription_id=prescription_id,
        predicted=pred_map,
        recorded=rec_map,
        monitor_verdict=monitor_verdict,
        params_out_of_range=oor_count,
        params_compared=compared,
        params_total=23,
        max_calibrated_prob_pct=max_cal_pct,
        max_implied_raw_prob_pct=max_raw_pct,
        parameters={name: 10.0 for name, _ in rs.REPORT_PARAMETERS},
    )


class TestReportHelpers(unittest.TestCase):
    def test_normalize_uom(self):
        self.assertEqual(rs._normalize_uom("mpa", "Metal Pressure"), "MPa")
        self.assertEqual(rs._normalize_uom("degC", "Metal Temp"), "°C")
        self.assertEqual(rs._normalize_uom("mn", "Clamp Tonnage"), "T")
        self.assertEqual(rs._normalize_uom("s", "Cooling Step"), "sec")
        self.assertEqual(rs._normalize_uom("m/s", "Speed 1"), "m/sec")
        self.assertEqual(rs._normalize_uom(None, "Biscuit Thickness"), "mm")

    def test_invert_calibrated_prob(self):
        with patch.object(rs, "PREDICTION_CALIBRATION_ENABLED", True), patch.object(
            rs, "PREDICTION_CALIBRATION_K", 0.02041
        ):
            raw = rs._invert_calibrated_prob(0.35)
            # 0.35 / (0.35 + 0.02041 * 0.65) ≈ 0.9635
            self.assertAlmostEqual(raw, 0.35 / (0.35 + 0.02041 * 0.65), places=6)
            self.assertGreater(raw, 0.96)
        self.assertEqual(rs._invert_calibrated_prob(0.0), 0.0)
        self.assertEqual(rs._invert_calibrated_prob(1.0), 1.0)

    def test_classify_inspection_state(self):
        now_ist = datetime(2026, 2, 15, 12, 0, tzinfo=rs.IST)
        recent = now_ist - timedelta(hours=12)
        overdue = now_ist - timedelta(hours=80)

        self.assertEqual(
            rs._classify_inspection_state("IN_PROGRESS", True, recent, now_ist),
            ("IN_PROGRESS", "PRELIMINARY_DEFECT_IN_PROGRESS"),
        )
        self.assertEqual(
            rs._classify_inspection_state("in_progress", False, recent, now_ist),
            ("IN_PROGRESS", "PENDING_INSPECTION"),
        )
        self.assertEqual(
            rs._classify_inspection_state("IN_PROGRESS", False, overdue, now_ist),
            ("IN_PROGRESS", "OVERDUE_INSPECTION"),
        )
        self.assertEqual(
            rs._classify_inspection_state("ng", False, recent, now_ist),
            ("NG", "STATUS_MISMATCH"),
        )
        self.assertEqual(
            rs._classify_inspection_state("OK", True, recent, now_ist),
            ("OK", "STATUS_MISMATCH"),
        )
        self.assertEqual(
            rs._classify_inspection_state("OK", False, recent, now_ist),
            ("OK", "CONFIRMED_OK"),
        )
        self.assertEqual(
            rs._classify_inspection_state("NG", True, recent, now_ist),
            ("NG", "CONFIRMED_DEFECT"),
        )

    def test_validate_report_period_preview_vs_export(self):
        self.assertFalse(rs.validate_report_period("all", for_export=False)[0])
        self.assertFalse(rs.validate_report_period("ytd", for_export=False)[0])
        self.assertFalse(
            rs.validate_report_period(
                "custom", start_date="2026-01-01", end_date="2026-03-01", for_export=False
            )[0]
        )

        self.assertTrue(rs.validate_report_period("all", for_export=True)[0])
        self.assertTrue(rs.validate_report_period("ytd", for_export=True)[0])
        self.assertTrue(
            rs.validate_report_period(
                "custom", start_date="2026-01-01", end_date="2026-03-01", for_export=True
            )[0]
        )


class TestFilteringAndAccuracy(unittest.TestCase):
    def setUp(self):
        self.rows = [
            _make_part_row(serial="P_OK_1", qr="QR1", status="OK", inspection_state="CONFIRMED_OK"),
            _make_part_row(
                serial="P_NG_INSCOPE",
                qr="QR2",
                status="NG",
                inspection_state="CONFIRMED_DEFECT",
                rec_ok="DEFECT",
                rec_defects={"blow_hole": "1"},
            ),
            _make_part_row(
                serial="P_NG_OTHER",
                qr="QR3",
                status="NG",
                inspection_state="CONFIRMED_DEFECT",
                rec_ok="DEFECT",
                rec_defects={"other": "1"},
            ),
            _make_part_row(
                serial="P_PRELIM",
                qr="QR4",
                status="IN_PROGRESS",
                inspection_state="PRELIMINARY_DEFECT_IN_PROGRESS",
                rec_ok="DEFECT",
                rec_defects={"porosity": "1"},
            ),
            _make_part_row(
                serial="P_PEND",
                qr="QR5",
                status="IN_PROGRESS",
                inspection_state="PENDING_INSPECTION",
                rec_ok="IN_PROGRESS",
            ),
            _make_part_row(
                serial="P_OVER",
                qr="QR6",
                status="IN_PROGRESS",
                inspection_state="OVERDUE_INSPECTION",
                rec_ok="IN_PROGRESS",
            ),
            _make_part_row(
                serial="P_UNSCAN",
                qr="QR7",
                status="OK",
                inspection_state="CONFIRMED_OK",
                pred_ok="NOT SCANNED",
                monitor_verdict="",
                oor_count=0,
                compared=0,
                max_cal_pct=0.0,
                max_raw_pct=0.0,
            ),
        ]

    def test_compute_report_filter_counts_and_filters(self):
        counts = rs.compute_report_filter_counts(self.rows)
        self.assertEqual(counts.total_parts, 7)
        self.assertEqual(counts.recorded_ok, 2)
        self.assertEqual(counts.recorded_defect, 3)
        self.assertEqual(counts.recorded_defect_in_progress, 1)
        self.assertEqual(counts.pending_inspection, 1)
        self.assertEqual(counts.overdue_inspection, 1)
        self.assertEqual(counts.not_scanned, 1)
        self.assertEqual(counts.scanned_parts, 6)
        self.assertEqual(counts.coverage_pct, 85.7)

        self.assertEqual(
            [r.part_serial for r in rs.filter_part_defect_records(self.rows, recorded_status="OVERDUE")],
            ["P_OVER"],
        )
        self.assertEqual(
            [r.part_serial for r in rs.filter_part_defect_records(self.rows, recorded_status="PRELIMINARY_DEFECT")],
            ["P_PRELIM"],
        )
        self.assertEqual(
            [r.part_serial for r in rs.filter_part_defect_records(self.rows, predicted_status="NOT_SCANNED")],
            ["P_UNSCAN"],
        )
        self.assertEqual(
            [r.part_serial for r in rs.filter_part_defect_records(self.rows, defect_category="blow_hole")],
            ["P_NG_INSCOPE"],
        )
        self.assertEqual(
            [r.part_serial for r in rs.filter_part_defect_records(self.rows, search="qr3")],
            ["P_NG_OTHER"],
        )

    def test_compute_prediction_accuracy_explains_zero_recall_and_scope(self):
        acc = rs.compute_prediction_accuracy(self.rows)
        self.assertEqual(acc.unscanned_count, 1)
        self.assertEqual(acc.pending_inspection_count, 2)
        self.assertEqual(acc.total_parts_evaluated, 4)
        self.assertEqual(acc.true_ok_count, 1)
        self.assertEqual(acc.actual_ok_count, 1)
        self.assertEqual(acc.actual_ng_count, 3)
        self.assertEqual(acc.false_ok_count, 3)
        self.assertEqual(acc.true_ng_count, 0)
        self.assertEqual(acc.actual_ng_in_scope_count, 2)
        self.assertEqual(acc.actual_ng_other_only_count, 1)
        self.assertEqual(acc.ok_accuracy_pct, 100.0)
        self.assertEqual(acc.ng_accuracy_pct, 0.0)
        self.assertEqual(acc.overall_accuracy_pct, 25.0)
        self.assertEqual(acc.balanced_accuracy_pct, 50.0)
        self.assertEqual(acc.max_calibrated_prob_pct, 35.0)
        self.assertGreater(acc.max_implied_raw_prob_pct, 96.0)
        self.assertEqual(len(acc.missed_defects), 3)
        self.assertTrue(acc.accuracy_interpretation_note)
        self.assertIn("35.0%", acc.accuracy_interpretation_note)


class TestMockedDbQueriesAndExports(unittest.TestCase):
    def test_fetch_hourly_recipe_mismatches_reconciles_shots_and_ignores_sentinel_zeros(self):
        fake_conn = MagicMock()
        fake_cur = MagicMock()
        fake_conn.cursor.return_value.__enter__.return_value = fake_cur

        coverage_rows = [
            # Hour 11: 100 total shots, 90 with setpoints -> 10 missing; has real + zero sentinel
            ("2026-02-10", 11, "UBE 850T-2", "S17", 100, 90),
            # Hour 10: only sentinel 0.00 PLC limits -> should be COMPLIANT, not MISMATCH DETECTED
            ("2026-02-10", 10, "UBE 850T-2", "S17", 50, 50),
            # Hour 09: traceability only, no setpoints -> NO SETPOINTS
            ("2026-02-10", 9, "UBE 850T-2", "S17", 20, 0),
        ]
        param_rows = [
            # Sentinel 0.00 parameter in both hours (0.00 min & max everywhere)
            ("2026-02-10", 11, "UBE 850T-2", "S17", 76, "Shot Acc Pressure", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            ("2026-02-10", 10, "UBE 850T-2", "S17", 76, "Shot Acc Pressure", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            # Genuine >=15% upper deviation in hour 11
            ("2026-02-10", 11, "UBE 850T-2", "S17", 76, "Metal Temp", 590.0, 590.0, 590.0, 720.0, 720.0, 720.0),
            # Within tolerance in hour 10
            ("2026-02-10", 10, "UBE 850T-2", "S17", 76, "Metal Temp", 595.0, 595.0, 595.0, 615.0, 615.0, 615.0),
        ]
        calib_rows = [
            (76, "S17", "UBE 850T-2", "Shot Acc Pressure", 12.0, 10.0, 14.0),
            (76, "S17", "UBE 850T-2", "Metal Temp", 600.0, 590.0, 610.0),
        ]
        fake_cur.fetchall.side_effect = [coverage_rows, param_rows, calib_rows]

        with patch.object(rs, "_get_db_conn", return_value=fake_conn):
            rows = rs.fetch_hourly_recipe_mismatches(die="S17", period="2026-02")

        self.assertEqual(len(rows), 3)
        by_hour = {r.hour_window: r for r in rows}

        h11 = by_hour["11:00 - 12:00"]
        self.assertEqual(h11.total_shots, 100)
        self.assertEqual(h11.setpoint_covered_shots, 90)
        self.assertEqual(h11.missing_setpoint_shots, 10)
        self.assertEqual(h11.status, "MISMATCH DETECTED")
        self.assertEqual(h11.deviated_parameters_count, 1)
        self.assertIn("Metal Temp", h11.upper_mismatches[0])
        self.assertEqual(h11.unavailable_parameters_count, 2)
        self.assertIn("Shot Acc Pressure (Lower)", h11.unavailable_parameters)
        self.assertIn("Shot Acc Pressure (Upper)", h11.unavailable_parameters)

        h10 = by_hour["10:00 - 11:00"]
        self.assertEqual(h10.status, "COMPLIANT")
        self.assertEqual(h10.deviated_parameters_count, 0)
        self.assertEqual(h10.unavailable_parameters_count, 2)

        h09 = by_hour["09:00 - 10:00"]
        self.assertEqual(h09.status, "NO SETPOINTS")
        self.assertEqual(h09.missing_setpoint_shots, 20)

    def test_fetch_prescribed_parameters_includes_linked_prescription_and_units(self):
        fake_conn = MagicMock()
        fake_cur = MagicMock()
        fake_conn.cursor.return_value = fake_cur

        schema_rows = [
            ("die_calibration", "calibration_date"),
            ("die_calibration", "created_at"),
            ("calibration_parameter", "UOM"),
        ]
        dt_prov = datetime(2025, 11, 1, 9, 0, tzinfo=timezone.utc)
        dt_eff_from = datetime(2025, 11, 1, 9, 0, tzinfo=timezone.utc)
        presc_rows = [
            (76, "S17", "UBE 850T-2", dt_prov, dt_eff_from, None, 6047, "furnace_metal_temp", 600.0, 590.0, 610.0, "degC"),
            (76, "S17", "UBE 850T-2", dt_prov, dt_eff_from, None, 6047, "metal_pressure", 50.0, 48.0, 52.0, "mpa"),
        ]
        fake_cur.fetchall.side_effect = [schema_rows, presc_rows]

        with patch.object(rs, "_get_db_conn", return_value=fake_conn):
            rows = rs.fetch_prescribed_parameters(die="S17", period="2026-02")

        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r.prescription_id, "76")
        self.assertEqual(r.parts_linked_count, 6047)
        self.assertTrue(r.is_active)
        self.assertEqual(r.effective_to, "Current (Active)")
        self.assertEqual(r.parameters["Metal Temp"].unit, "°C")
        self.assertEqual(r.parameters["Metal Pressure"].unit, "MPa")

    def test_excel_standard_write_only_and_csv_stream(self):
        sample_presc = [
            rs.PrescribedParameterRow(
                machine_id="UBE 850T-2",
                die_id="S17",
                prescription_id="76",
                date_provided="2026-01-15 09:00",
                effective_from="2026-01-15 09:00",
                effective_to="Current (Active)",
                is_active=True,
                parts_linked_count=2,
                units=rs.REPORT_PARAMETER_UNITS,
                parameters={
                    name: rs.ParameterMinMeanMax(min=1.0, mean=2.0, max=3.0, unit=rs.REPORT_PARAMETER_UNITS[name])
                    for name, _ in rs.REPORT_PARAMETERS
                },
            )
        ]
        sample_parts = [
            _make_part_row(serial="P100", status="OK", inspection_state="CONFIRMED_OK"),
            _make_part_row(
                serial="P101",
                status="NG",
                inspection_state="CONFIRMED_DEFECT",
                rec_ok="DEFECT",
                rec_defects={"blow_hole": "1"},
            ),
        ]
        sample_recipe = [
            rs.HourlyRecipeMismatchRow(
                date="2026-02-10",
                hour_window="11:00 - 12:00",
                machine_id="UBE 850T-2",
                die_id="S17",
                total_shots=100,
                setpoint_covered_shots=90,
                missing_setpoint_shots=10,
                mismatched_shots=0,
                mismatch_rate_pct=0.0,
                deviated_parameters_count=0,
                unavailable_parameters_count=1,
                lower_mismatches=[],
                upper_mismatches=[],
                deviated_parameters=[],
                unavailable_parameters=["Shot Acc Pressure (Lower)"],
                status="COMPLIANT",
            )
        ]

        with patch.object(rs, "count_report_matching_parts", return_value=2), patch.object(
            rs, "fetch_prescribed_parameters", return_value=sample_presc
        ), patch.object(rs, "fetch_part_defect_comparisons", return_value=sample_parts), patch.object(
            rs, "fetch_hourly_recipe_mismatches", return_value=sample_recipe
        ):
            # 1. Standard styled workbook
            buf_std = rs.generate_report_excel_workbook(period="all", include_full_history=True)
            wb_std = openpyxl.load_workbook(buf_std, read_only=True)
            self.assertEqual(
                wb_std.sheetnames,
                ["Prescription history", "Predicted vs Actual", "Prediction Accuracy", "Hourly Mismatches"],
            )
            wb_std.close()

            # 2. Streaming write_only workbook path
            with patch.object(rs, "REPORT_XLSX_STREAM_THRESHOLD", 1):
                buf_stream = rs.generate_report_excel_workbook(period="all", include_full_history=True)
                wb_stream = openpyxl.load_workbook(buf_stream, read_only=True)
                self.assertEqual(
                    wb_stream.sheetnames,
                    ["Prescription history", "Predicted vs Actual", "Prediction Accuracy", "Hourly Mismatches"],
                )
                ws2_rows = list(wb_stream["Predicted vs Actual"].iter_rows(values_only=True))
                # Streaming write_only writes 1 header row + 2 data rows
                self.assertEqual(len(ws2_rows), 3)
                self.assertIn("Inspection State", ws2_rows[0])
                self.assertTrue(any("(MPa)" in str(c) for c in ws2_rows[0]))
                wb_stream.close()

            # 3. Streaming CSV export
            csv_bytes = b"".join(rs.generate_report_csv_stream(period="all"))
            csv_text = csv_bytes.decode("utf-8-sig")
            parsed = list(csv.reader(io.StringIO(csv_text)))
            self.assertEqual(len(parsed), 3)  # header + 2 parts
            self.assertIn("Inspection State", parsed[0])
            self.assertTrue(any("(MPa)" in col for col in parsed[0]))


if __name__ == "__main__":
    unittest.main()
