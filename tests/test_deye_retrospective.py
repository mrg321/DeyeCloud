import sys
import unittest
from copy import deepcopy
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from analyze_deye_day import analyze_day, hourly_energy, report_workbook, run
from deye_history_quality import MADRID, day_bounds
from deye_private_store import valid_data_path, valid_workbook_path
from deye_tou import Period
from deye_workbook import SHEET_NS, add_retrospective_sheet
from recommend_deye import settings


DAY = date(2026, 11, 23)


def config():
    return settings({"battery_nominal_kwh": 16, "battery_usable_kwh": 16,
                     "grid_kw": 5.75, "battery_kw": 3, "verified_device_minimum_soc": 30,
                     "tou_search_passes": 1, "targets": [30, 60]})


def samples(day):
    start, end = day_bounds(day)
    result = []
    for stamp in range(start, end, 300):
        iso = datetime.fromtimestamp(stamp, MADRID).isoformat()
        result.extend([
            {"timestamp": iso, "key": "TotalConsumptionPower", "value": 1000, "unit": "W"},
            {"timestamp": iso, "key": "TotalDCInputPower", "value": 0, "unit": "W"},
        ])
    result.append({"timestamp": datetime.fromtimestamp(start, MADRID).isoformat(),
                   "key": "SOC", "value": 50, "unit": "%"})
    return result


def snapshot(day):
    starts = (0, 5, 8, 13, 17, 21)
    periods = [dict(Period(hour, 30, hour < 8, 3000).record(), enableGeneration=False)
               for hour in starts]
    return {
        "date": str(day),
        "parameters": {
            "deye_read_tou": {"status": "available", "data": {
                "touAction": "on", "timeUseSettingItems": periods}},
            "deye_read_battery_settings": {"status": "available", "data": {
                "battShutDownCapacity": 10, "battLowCapacity": 15,
                "maxChargeCurrent": 100, "maxDischargeCurrent": 100}},
        },
    }


def source_data(day):
    return ({"date": str(day), "energy_unit": "kWh", "energy": {
                "device": {"Consumption": 24, "Production": 0, "ElectricityPurchasing": 18},
                "station": {}}},
            {"date": str(day), "samples": samples(day)})


def issued_report():
    periods = [Period(hour, 30, hour < 8, 3000).record() for hour in (0, 5, 8, 13, 17, 21)]
    return {"date": str(DAY), "forecast": {"source": "fixture", "pv_kwh": 8,
            "models": {"fixture_model": {"pv_kwh": 9}}},
            "recommendation": {"decision": "hold", "confidence": "medium",
                "expected_load_kwh": 30, "forecast_pv_kwh": 7},
            "tou_simulation": {"decision_reason": "fixture", "confidence": "medium",
                "current_soc": 50, "estimated_midnight_soc": 45,
                "revision_inputs": {"config": config()},
                "strategies": {"full": {"periods": periods, "hours": [], "net_cost_eur": 1,
                    "objective_eur": 1, "peak_import_kwh": 0, "grid_charge_kwh": 0,
                    "soc_at_18": 50, "soc_at_22": 40, "final_soc": 30}}}}


class MemoryStore:
    def __init__(self, entries):
        self.entries = deepcopy(entries)
        self.issue = None

    def read(self, path):
        if not valid_data_path(path):
            raise ValueError("PRIVATE_PATH_INVALID")
        return deepcopy(self.entries.get(path))

    def upsert_issue(self, title, body, issue_number=None):
        if self.issue is None:
            self.issue = {"number": 42, "url": "https://example.invalid/issues/42"}
        self.issue["title"] = title
        self.issue["body"] = body
        return {"number": self.issue["number"], "url": self.issue["url"]}

    def publish(self, changes):
        if any(not (valid_data_path(path) or valid_workbook_path(path)) for path in changes):
            raise ValueError("PRIVATE_PATH_INVALID")
        self.entries.update(deepcopy(changes))


class RetrospectiveTests(unittest.TestCase):
    def test_hourly_integration_supports_23_and_25_hour_days(self):
        for day, expected_hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
            start, end = day_bounds(day)
            readings = [{"timestamp": datetime.fromtimestamp(stamp, MADRID).isoformat(),
                         "key": "power", "value": 1000, "unit": "W"}
                        for stamp in range(start, end, 300)]
            hourly, coverage = hourly_energy(readings, day, "power", expected_hours)
            self.assertEqual(len(hourly), expected_hours)
            self.assertTrue(all(abs(value - 1) < 1e-9 for value in hourly))
            self.assertGreaterEqual(coverage, 2700)
        day = date(2026, 11, 23)
        start, _ = day_bounds(day)
        incomplete = [{"timestamp": datetime.fromtimestamp(stamp, MADRID).isoformat(),
                       "key": "power", "value": 1000, "unit": "W"}
                      for stamp in range(start, start + 3600, 300)
                      if stamp not in {start + 600, start + 900}]
        with self.assertRaisesRegex(ValueError, "SAMPLE_GAP_EXCEEDS_LIMIT"):
            hourly_energy(incomplete, day, "power", 1)

    def test_hindsight_results_compare_to_saved_suggestion_and_keep_both_sheets(self):
        daily, intraday = source_data(DAY)
        result = analyze_day(DAY, daily, intraday, snapshot(DAY - timedelta(days=1)),
                             issued_report(), config())
        self.assertEqual(result["status"], "complete")
        self.assertEqual(len(result["hourly"]), 24)
        self.assertEqual(result["issued_comparison_status"],
                         "compared with the saved recommendation for this date")
        self.assertIn("saving_vs_issued_eur", result["optimizations"]["tariff_aligned"])
        self.assertIn("saving_vs_issued_eur", result["optimizations"]["unconstrained"])
        self.assertTrue(result["optimizations"]["tariff_aligned"]["feasible"])
        self.assertTrue(result["optimizations"]["unconstrained"]["feasible"])
        diagnostics = result["forecast_diagnostics"]
        self.assertAlmostEqual(diagnostics["pv"]["error_kwh"], -7)
        self.assertAlmostEqual(diagnostics["consumption"]["error_kwh"], -6)
        self.assertAlmostEqual(diagnostics["soc_initial"]["error_points"], 5)
        self.assertAlmostEqual(diagnostics["pv_by_model"]["fixture_model"]["error_kwh"], -9)

        workbook = report_workbook(DAY, daily, intraday, issued_report(), result)
        repeated = add_retrospective_sheet(workbook, result)
        with ZipFile(BytesIO(workbook)) as original, ZipFile(BytesIO(repeated)) as archive:
            self.assertIsNone(archive.testzip())
            book = archive.read("xl/workbook.xml")
            self.assertEqual(book.count(b'name="Recommendation"'), 1)
            self.assertEqual(book.count(b'name="Retrospective"'), 1)
            sheets = list(ElementTree.fromstring(book).iter(f"{{{SHEET_NS}}}sheet"))
            sheet_names = [sheet.get("name") for sheet in sheets]
            recommendation_id = next(sheet.get("sheetId") for sheet in
                                     sheets
                                     if sheet.get("name") == "Recommendation")
            self.assertEqual(sheet_names[-1], "Retrospective")
            self.assertIn(f"xl/worksheets/sheet{recommendation_id}.xml", archive.namelist())
            self.assertEqual(archive.read(f"xl/worksheets/sheet{recommendation_id}.xml"),
                             original.read(f"xl/worksheets/sheet{recommendation_id}.xml"))
            retrospective_id = next(sheet.get("sheetId") for sheet in sheets
                                     if sheet.get("name") == "Retrospective")
            content = archive.read(f"xl/worksheets/sheet{retrospective_id}.xml")
            self.assertIn(b"PV production", content)
            self.assertIn(b"Error (percentage points)", content)

    def test_forecast_diagnostics_tolerate_missing_recommendation_fields(self):
        daily, intraday = source_data(DAY)
        result = analyze_day(DAY, daily, intraday, snapshot(DAY - timedelta(days=1)),
                             None, config())
        diagnostics = result["forecast_diagnostics"]
        self.assertIsNone(diagnostics["pv"]["forecast_kwh"])
        self.assertIsNone(diagnostics["consumption"]["error_kwh"])
        self.assertIsNone(diagnostics["soc_initial"]["estimated_midnight_pct"])
        self.assertAlmostEqual(diagnostics["soc_initial"]["observed_opening_pct"], 50)

    def test_daily_run_updates_the_same_private_issue_and_report(self):
        daily, intraday = source_data(DAY)
        entries = {
            "config/recommendation.json": {
                "latitude": 40.5, "longitude": -3.9, "pv_kwp": 6,
                "tilt": 23, "azimuth": -67,
                "battery_nominal_kwh": 16, "battery_usable_kwh": 16, "grid_kw": 5.75,
                "battery_kw": 3, "verified_device_minimum_soc": 30,
                "tou_search_passes": 1, "targets": [30, 60],
            },
            f"daily/{DAY}.json": daily,
            f"intraday/{DAY}.json": intraday,
            f"evening/{DAY - timedelta(days=1)}.json": snapshot(DAY - timedelta(days=1)),
            f"recommendations/{DAY}.json": issued_report(),
        }
        store = MemoryStore(entries)
        self.assertEqual(run(store, DAY, dry_run=True), "DRY_RUN_COMPLETED")
        self.assertIsNone(store.issue)
        self.assertNotIn(f"retrospectives/{DAY}.json", store.entries)
        self.assertEqual(run(store, DAY), "RECORDED_COMPLETE")
        self.assertEqual(run(store, DAY), "RECORDED_COMPLETE")
        report = store.entries[f"retrospectives/{DAY}.json"]
        self.assertEqual(report["issue_number"], 42)
        self.assertEqual(store.issue["title"], f"Deye retrospective optimization · {DAY}")
        self.assertIn(f"reports/closed/{DAY}.xlsx", store.entries)
        self.assertIn("Sin alineación tarifaria", store.issue["body"])
        self.assertIn("Errores de previsión y SOC", store.issue["body"])


if __name__ == "__main__":
    unittest.main()
