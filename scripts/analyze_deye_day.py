"""Replay a closed telemetry day and publish retrospective results."""

import argparse
from bisect import bisect_right
from datetime import date, datetime, timedelta
from math import ceil
import os
import re
from time import monotonic

if __package__:
    from .deye_history_quality import MADRID, day_bounds, numeric, sample_time
    from .deye_private_store import GitHubPrivateStore, PrivateStoreError
    from .deye_tou import Hour, Period, comparison, model_limits, read_periods, simulate
    from .deye_workbook import (add_recommendation_sheet, add_retrospective_sheet,
                                collection_workbook)
    from .recommend_deye import day_type, import_price, settings
else:
    from deye_history_quality import MADRID, day_bounds, numeric, sample_time
    from deye_private_store import GitHubPrivateStore, PrivateStoreError
    from deye_tou import Hour, Period, comparison, model_limits, read_periods, simulate
    from deye_workbook import (add_recommendation_sheet, add_retrospective_sheet,
                               collection_workbook)
    from recommend_deye import day_type, import_price, settings


POWER_KEYS = {"load": "TotalConsumptionPower", "pv": "TotalDCInputPower"}
ENERGY_KEYS = {"load": ("Consumption", "consumptionValue"),
               "pv": ("Production", "generationValue"),
               "grid": ("ElectricityPurchasing", "purchaseValue")}
ISSUE_PREFIX = "Deye retrospective optimization · "


def hourly_energy(samples, day, key, daily_total):
    """Integrate observed power spans, requiring at least 45 minutes per hour."""
    target = numeric(daily_total)
    if target is None or target < 0:
        raise ValueError("DAILY_ENERGY_UNAVAILABLE")
    start, end = day_bounds(day)
    points = {}
    for row in samples:
        if row.get("key") != key:
            continue
        stamp, error = sample_time(row.get("timestamp"), None)
        value, unit = numeric(row.get("value")), row.get("unit")
        if (error or stamp is None or not start <= stamp.timestamp() < end
                or unit not in ("W", "kW") or value is None or value < 0):
            raise ValueError("INVALID_POWER_SAMPLE")
        seconds = stamp.timestamp()
        if seconds in points:
            raise ValueError("DUPLICATE_POWER_SAMPLE")
        points[seconds] = value / 1000 if unit == "W" else value

    count = (end - start) // 3600
    energy, covered = [0.] * count, [0.] * count
    ordered = sorted(points.items())
    for (left, first), (right, second) in zip(ordered, ordered[1:]):
        if right - left > 600:
            raise ValueError("SAMPLE_GAP_EXCEEDS_LIMIT")
        slope = (second - first) / (right - left)
        origin = left
        while left < right:
            index = int((left - start) // 3600)
            stop = min(right, start + (index + 1) * 3600)
            power_left = first + slope * (left - origin)
            power_right = first + slope * (stop - origin)
            seconds = stop - left
            energy[index] += (power_left + power_right) * seconds / 7200
            covered[index] += seconds
            left = stop
    if len(covered) != count or not covered or min(covered) < 2700:
        raise ValueError("INSUFFICIENT_HOURLY_COVERAGE")

    estimates = [value * 3600 / seconds for value, seconds in zip(energy, covered)]
    observed = sum(estimates)
    if target == 0:
        if observed > 0.01:
            raise ValueError("DAILY_ENERGY_MISMATCH")
        normalized = [0.] * count
    else:
        if observed <= 0 or not 0.65 <= observed / target <= 1.35:
            raise ValueError("DAILY_ENERGY_MISMATCH")
        normalized = [value * target / observed for value in estimates]
    return normalized, min(covered)


def opening_soc(samples, day):
    start, end = day_bounds(day)
    readings = []
    for row in samples:
        if row.get("key") not in {"SOC", "BMSSOC"} or row.get("unit") != "%":
            continue
        stamp, error = sample_time(row.get("timestamp"), None)
        value = numeric(row.get("value"))
        if (not error and stamp is not None and value is not None and 0 <= value <= 100
                and start <= stamp.timestamp() <= min(start + 600, end)):
            readings.append((stamp.timestamp(), value))
    if not readings:
        raise ValueError("MISSING_OPENING_SOC")
    first_time = min(stamp for stamp, _ in readings)
    values = [value for stamp, value in readings if stamp == first_time]
    if len(values) > 1 and max(values) - min(values) > 10:
        raise ValueError("CONFLICTING_OPENING_SOC")
    return sum(values) / len(values)


def reported_energy(daily, label):
    key, station_key = ENERGY_KEYS[label]
    device = daily.get("energy", {}).get("device", {})
    station = daily.get("energy", {}).get("station", {})
    value = numeric(device.get(key))
    if value is None or value < 0:
        value = numeric(station.get(station_key))
    return value if value is not None and value >= 0 else None


def issued_periods(report):
    try:
        rows = report["tou_simulation"]["strategies"]["full"]["periods"]
        if len(rows) != 6:
            return None
        periods = []
        for row in rows:
            if (not re.fullmatch(r"(?:[01][0-9]|2[0-3])00", row["time"])
                    or type(row["soc"]) is not int or not 0 <= row["soc"] <= 100
                    or type(row["power"]) is not int or row["power"] <= 0
                    or type(row["enableGridCharge"]) is not bool):
                return None
            periods.append(Period(int(row["time"][:2]), row["soc"],
                                  row["enableGridCharge"], row["power"]))
        starts = [period.hour for period in periods]
        return tuple(periods) if starts == sorted(set(starts)) else None
    except (KeyError, TypeError):
        return None


def forecast_error(forecast, observed):
    """Return signed observed-minus-forecast error fields when both exist."""
    forecast_value, observed_value = numeric(forecast), numeric(observed)
    if (forecast_value is None or forecast_value < 0 or observed_value is None
            or observed_value < 0):
        return {"forecast_kwh": None, "observed_kwh": observed_value,
                "error_kwh": None, "error_pct": None}
    error = observed_value - forecast_value
    return {"forecast_kwh": forecast_value, "observed_kwh": observed_value,
            "error_kwh": error,
            "error_pct": error / forecast_value * 100 if forecast_value else None}


def forecast_diagnostics(recommendation, observed, opening):
    """Summarize saved forecast errors without requiring new source data."""
    if not isinstance(recommendation, dict):
        recommendation = {}
    proposed = recommendation.get("recommendation")
    weather = recommendation.get("forecast")
    tou = recommendation.get("tou_simulation")
    proposed = proposed if isinstance(proposed, dict) else {}
    weather = weather if isinstance(weather, dict) else {}
    tou = tou if isinstance(tou, dict) else {}
    pv = forecast_error(proposed.get("forecast_pv_kwh", weather.get("pv_kwh")),
                        observed.get("production_kwh"))
    model_forecasts = {}
    models = weather.get("models")
    for model, values in (models.items() if isinstance(models, dict) else ()):
        if isinstance(values, dict):
            model_forecasts[model] = forecast_error(values.get("pv_kwh"),
                                                      observed.get("production_kwh"))
    midnight = numeric(tou.get("estimated_midnight_soc"))
    if midnight is None or not 0 <= midnight <= 100:
        midnight = None
    return {
        "pv": pv,
        "consumption": forecast_error(proposed.get("expected_load_kwh"),
                                       observed.get("consumption_kwh")),
        "pv_by_model": model_forecasts,
        "soc_initial": {"estimated_midnight_pct": midnight,
                        "observed_opening_pct": opening,
                        "error_points": opening - midnight if midnight is not None else None},
    }


def analyze_day(day, daily, intraday, snapshot, recommendation, config, *,
                tariff_config_source="saved_recommendation", config_warning=None):
    if (daily.get("date") != str(day) or intraday.get("date") != str(day)
            or snapshot.get("date") != str(day - timedelta(days=1))):
        raise ValueError("SOURCE_DATE_MISMATCH")
    if daily.get("energy_unit") != "kWh":
        raise ValueError("DAILY_ENERGY_UNIT_INVALID")
    if recommendation is not None and recommendation.get("date") != str(day):
        recommendation = None
    samples = intraday.get("samples")
    if not isinstance(samples, list):
        raise ValueError("INTRADAY_DATA_UNAVAILABLE")
    totals = {name: reported_energy(daily, name) for name in ENERGY_KEYS}
    load, load_coverage = hourly_energy(samples, day, POWER_KEYS["load"], totals["load"])
    pv, pv_coverage = hourly_energy(samples, day, POWER_KEYS["pv"], totals["pv"])
    initial = opening_soc(samples, day)
    current = read_periods(snapshot)
    limits = model_limits(snapshot, config)
    kind = day_type(day, config)
    if kind is None:
        raise ValueError("TARIFF_SCHEDULE_UNAVAILABLE")

    hours = []
    start, end = day_bounds(day)
    for stamp in range(start, end, 3600):
        local = datetime.fromtimestamp(stamp, MADRID)
        band = ("valley" if kind != "weekday" else
                next(name for first, last, name in config["weekday_periods"]
                     if first <= local.hour < last))
        index = (stamp - start) // 3600
        hours.append(Hour(local.isoformat(), local.hour, load[index], pv[index],
                          import_price(local.hour, kind, config), band))

    optimizations = {}
    for name, constrained in (("tariff_aligned", True), ("unconstrained", False)):
        outcome = comparison(hours, current, initial, limits, config, night_hours=set(),
                             enforce_tariff_alignment=constrained, require_savings=False,
                             enforce_peak_charge_policy=constrained)
        optimal = outcome["strategies"]["full"]
        required_soc = ceil(max(limits[0], config["verified_device_minimum_soc"] or 0))
        starts = [int(period["time"][:2]) for period in optimal["periods"]]
        current_starts = [period.hour for period in current]
        required_starts = {int(value[:2]) for value in
                           outcome["tariff_alignment"]["required_starts"]}
        peak_hours = {row.hour for row in hours if row.band == "peak"}
        new_peak_charge = {
            hour for hour in peak_hours
            if optimal["periods"][bisect_right(starts, hour) - 1]["enableGridCharge"]
        } - {
            hour for hour in peak_hours
            if current[bisect_right(current_starts, hour) - 1].grid
        }
        feasibility_issues = []
        if optimal["minimum_soc"] + 1e-9 < limits[0]:
            feasibility_issues.append("TOU_RESERVE_UNREACHABLE")
        if any(period["soc"] < required_soc for period in optimal["periods"]):
            feasibility_issues.append("TOU_TARGET_BELOW_RESERVE")
        if constrained and not required_starts.issubset(starts):
            feasibility_issues.append("TOU_TARIFF_ALIGNMENT_REQUIRED")
        if constrained and new_peak_charge:
            feasibility_issues.append("TOU_NEW_PEAK_GRID_CHARGE")
        feasible = not feasibility_issues
        optimizations[name] = {
            "tariff_alignment": constrained,
            "current": outcome["strategies"]["current"],
            "optimal": optimal,
            "tariff_alignment_result": outcome["tariff_alignment"],
            "evaluated_plans": outcome["evaluated_plans"],
            "feasible": feasible,
            "feasibility_issues": feasibility_issues,
        }

    result = {
        "schema_version": 1,
        "date": str(day),
        "status": "complete",
        "tariff_config_source": tariff_config_source,
        "optimization_method": "coordinate search; not guaranteed to find a global minimum",
        "data_quality": "hourly coverage >= 45 min; daily totals used for profile normalization",
        "opening_soc": initial,
        "observed": {"consumption_kwh": totals["load"], "production_kwh": totals["pv"],
                     "grid_purchase_kwh": totals["grid"],
                     "load_minimum_hour_coverage_seconds": load_coverage,
                     "pv_minimum_hour_coverage_seconds": pv_coverage},
        "optimizations": optimizations,
        "issues": [config_warning] if config_warning else [],
    }
    result["forecast_diagnostics"] = forecast_diagnostics(recommendation, result["observed"], initial)
    if config_warning:
        result["status"] = "partial"
    for name, strategy in optimizations.items():
        if not strategy["feasible"]:
            result["status"] = "partial"
            result["issues"].extend(strategy["feasibility_issues"])

    proposed = issued_periods(recommendation) if recommendation else None
    if proposed is None:
        result["status"] = "partial"
        result["issued_comparison_status"] = "unavailable: no saved six-period recommendation"
        result["issues"].append("ISSUED_TOU_RECOMMENDATION_UNAVAILABLE")
    else:
        issued = simulate(hours, proposed, initial, limits, config, detail=True)
        result["issued_comparison_status"] = "compared with the saved recommendation for this date"
        result["issued_periods"] = [period.record() for period in proposed]
        result["issued_simulation"] = issued
        for strategy in optimizations.values():
            strategy["saving_vs_issued_eur"] = issued["objective_eur"] - strategy["optimal"]["objective_eur"]
            strategy["cost_delta_vs_issued_eur"] = (
                strategy["optimal"]["net_cost_eur"] - issued["net_cost_eur"])

    result["hourly"] = [
        {"hour": row["hour"], "band": row["band"], "load_kwh": row["load_kwh"],
         "pv_kwh": row["pv_kwh"], "import_kwh": row["import_kwh"],
         "soc_start": row["soc_start"], "soc_end": row["soc_end"], "cost_eur": row["cost_eur"]}
        for row in optimizations["tariff_aligned"]["current"]["hours"]
    ]
    return result


def issue_body(report):
    lines = [
        f"# Retrospective optimization · {report['date']}",
        "",
        f"**Estado:** {report['status']}",
        f"**Calidad de datos:** {report.get('data_quality', 'no disponible')}",
        f"**Origen de tarifas y configuración:** {report.get('tariff_config_source', 'no disponible')}",
        f"**Método:** {report.get('optimization_method', 'no disponible')}",
        f"**SOC inicial medido:** {report.get('opening_soc')} %",
        "",
        "El coste es una simulación con la telemetría y tarifas configuradas, no una factura.",
    ]
    if report.get("issues"):
        lines.extend(["", "**Limitaciones:** " + ", ".join(report["issues"])])
    diagnostics = report.get("forecast_diagnostics") or {}
    if diagnostics:
        lines.extend(["", "## Errores de previsión y SOC", "",
                      "Error de energía = observado menos previsto.", "",
                      "| Magnitud | Previsto | Observado | Error |", "|---|---:|---:|---:|"])
        for key, label in (("pv", "Producción FV (kWh)"), ("consumption", "Consumo (kWh)")):
            item = diagnostics.get(key) or {}
            error, pct = item.get("error_kwh"), item.get("error_pct")
            shown_error = (f"{error:+.3f} ({pct:+.1f}%)" if error is not None and pct is not None
                           else f"{error:+.3f}" if error is not None else "no disponible")
            forecast, actual = item.get("forecast_kwh"), item.get("observed_kwh")
            lines.append(f"| {label} | {forecast if forecast is not None else 'no disponible'} | "
                         f"{actual if actual is not None else 'no disponible'} | {shown_error} |")
        soc = diagnostics.get("soc_initial") or {}
        error = soc.get("error_points")
        midnight, opening = soc.get("estimated_midnight_pct"), soc.get("observed_opening_pct")
        lines.append(f"| SOC inicial (puntos %) | {midnight if midnight is not None else 'no disponible'} | "
                     f"{opening if opening is not None else 'no disponible'} | "
                     f"{f'{error:+.2f}' if error is not None else 'no disponible'} |")
        for model, item in diagnostics.get("pv_by_model", {}).items():
            error = item.get("error_kwh")
            forecast, actual = item.get("forecast_kwh"), item.get("observed_kwh")
            lines.append(f"| FV {model} (kWh) | {forecast if forecast is not None else 'no disponible'} | "
                         f"{actual if actual is not None else 'no disponible'} | "
                         f"{f'{error:+.3f}' if error is not None else 'no disponible'} |")
    lines.extend(["", "## Comparación de costes", "",
                  "Coste neto modelado (importación menos crédito por exportación); la diferencia es "
                  "óptimo menos propuesta, por lo que un valor negativo mejora la propuesta.",
                  "", "| Escenario | Coste neto (EUR) | Diferencia frente a propuesta (EUR) |",
                  "|---|---:|---:|"])
    issued = report.get("issued_simulation")
    lines.append("| Propuesta emitida | " +
                 (f"{issued['net_cost_eur']:.4f} | 0.0000 |" if issued else "no disponible | no disponible |"))
    for name, strategy in report.get("optimizations", {}).items():
        label = "Óptimo alineado con tarifas" if name == "tariff_aligned" else "Óptimo sin alineación tarifaria"
        delta = strategy.get("cost_delta_vs_issued_eur")
        lines.append(f"| {label} | {strategy['optimal']['net_cost_eur']:.4f} | "
                     f"{f'{delta:+.4f}' if delta is not None else 'no disponible'} |")
    lines.extend(["", "La diferencia de objetivo incluye el valor terminal estimado de la batería; "
                  "el ahorro de objetivo frente a la propuesta es distinto del cambio en coste neto."])
    if report.get("issued_periods"):
        lines.extend(["", "## Propuesta emitida", "",
                      "| Inicio | SOC objetivo (%) | Carga de red | Potencia (W) |",
                      "|---|---:|:---:|---:|"])
        lines.extend(f"| {period['time']} | {period['soc']} | "
                     f"{'ON' if period['enableGridCharge'] else 'OFF'} | {period['power']} |"
                     for period in report["issued_periods"])
    for name, strategy in report.get("optimizations", {}).items():
        optimum = strategy["optimal"]
        lines.extend([
            "",
            f"## {'Alineada con tramos tarifarios' if name == 'tariff_aligned' else 'Sin alineación tarifaria'}",
            f"- Alineación tarifaria exigida: {'sí' if strategy['tariff_alignment'] else 'no'}",
            f"- Regla de no cargar en punta: "
            f"{'activa' if strategy['tariff_alignment_result']['peak_charge_policy_enforced'] else 'desactivada'}",
            f"- Cumple reserva física: {'sí' if strategy['feasible'] else 'no'}",
            f"- Coste modelado con la configuración aplicada: {strategy['current']['net_cost_eur']:.4f} EUR",
            f"- Coste modelado óptimo: {optimum['net_cost_eur']:.4f} EUR",
            f"- Mejora del objetivo frente a la propuesta emitida (incluye valor terminal): "
            f"{strategy.get('saving_vs_issued_eur', 'no disponible')} EUR",
            "",
            "| Inicio | SOC objetivo (%) | Carga de red | Potencia (W) |",
            "|---|---:|:---:|---:|",
        ])
        lines.extend(
            f"| {period['time']} | {period['soc']} | "
            f"{'ON' if period['enableGridCharge'] else 'OFF'} | {period['power']} |"
            for period in optimum["periods"])
    if report.get("hourly"):
        lines.extend(["", "## Distribución horaria medida", "",
                      "| Hora Madrid | Tarifa | Consumo (kWh) | FV (kWh) |",
                      "|---|---|---:|---:|"])
        lines.extend(f"| {row['hour']} | {row['band']} | {row['load_kwh']:.3f} | {row['pv_kwh']:.3f} |"
                     for row in report["hourly"])
        lines.append(f"| **Total** |  | **{sum(row['load_kwh'] for row in report['hourly']):.3f}** | "
                     f"**{sum(row['pv_kwh'] for row in report['hourly']):.3f}** |")
    return "\n".join(lines)


def report_workbook(day, daily, intraday, recommendation, report):
    changes = {}
    if isinstance(daily, dict) and isinstance(daily.get("energy"), dict):
        changes[f"daily/{day}.json"] = daily
    if isinstance(intraday, dict) and isinstance(intraday.get("samples"), list):
        changes[f"intraday/{day}.json"] = intraday
    workbook = collection_workbook(changes, "closed", str(day))
    rec = recommendation or {
        "date": str(day), "forecast": {"source": "Unavailable", "confidence": "unavailable", "issues": []},
        "recommendation": {"decision": "Unavailable", "confidence": "low", "issues": []},
    }
    return add_retrospective_sheet(add_recommendation_sheet(workbook, rec), report)


def run(store, day, *, dry_run=False):
    installation = store.read("config/recommendation.json")
    night_settings = store.read("config/night_soc.json")
    if night_settings is not None:
        if not isinstance(night_settings, dict):
            raise ValueError("INVALID_NIGHT_SOC_SETTINGS")
        installation = {**(installation or {}), **night_settings}
    daily = store.read(f"daily/{day}.json")
    intraday = store.read(f"intraday/{day}.json")
    snapshot = store.read(f"evening/{day - timedelta(days=1)}.json")
    recommendation = store.read(f"recommendations/{day}.json")
    if recommendation is not None and recommendation.get("date") != str(day):
        recommendation = None
    config = settings(installation, require_installation=True)
    saved_config = ((recommendation or {}).get("tou_simulation") or {}).get(
        "revision_inputs", {}).get("config")
    config_source, config_warning = "current_private_config_fallback", "HISTORICAL_TARIFF_CONFIG_UNAVAILABLE"
    if isinstance(saved_config, dict):
        try:
            config = settings(saved_config, require_installation=True)
            config_source, config_warning = "saved_recommendation", None
        except (ValueError, TypeError, KeyError):
            config_warning = "HISTORICAL_TARIFF_CONFIG_INVALID"

    if not all((daily, intraday, snapshot)):
        report = {"schema_version": 1, "date": str(day), "status": "abstain",
                  "data_quality": "required telemetry or the previous-evening snapshot is missing",
                  "opening_soc": None, "observed": {}, "optimizations": {},
                  "issued_comparison_status": "unavailable", "issues": ["RETROSPECTIVE_INPUTS_MISSING"]}
    else:
        try:
            report = analyze_day(day, daily, intraday, snapshot, recommendation, config,
                                 tariff_config_source=config_source, config_warning=config_warning)
        except (ValueError, TypeError, KeyError) as error:
            report = {"schema_version": 1, "date": str(day), "status": "abstain",
                      "data_quality": "required telemetry or configuration failed validation",
                      "opening_soc": None, "observed": {}, "optimizations": {},
                      "issued_comparison_status": "unavailable", "issues": [str(error)]}

    title = ISSUE_PREFIX + str(day)
    existing = store.read(f"retrospectives/{day}.json") or {}
    if not dry_run:
        workbook = report_workbook(day, daily or {}, intraday or {}, recommendation, report)
        issue = store.upsert_issue(title, issue_body(report), existing.get("issue_number"))
        report["issue_number"], report["issue_url"] = issue["number"], issue["url"]
        workbook = add_retrospective_sheet(workbook, report)
        store.publish({f"retrospectives/{day}.json": report,
                       f"reports/closed/{day}.xlsx": workbook})
        return "RECORDED_" + report["status"].upper()
    return "DRY_RUN_COMPLETED"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Closed day to evaluate, YYYY-MM-DD; defaults to yesterday in Madrid.")
    parser.add_argument("--dry-run", action="store_true", help="Compute without creating an issue or publishing.")
    args = parser.parse_args(argv)
    dry_run = args.dry_run or os.environ.get("DEYE_RETROSPECTIVE_DRY_RUN") == "true"
    if not dry_run and os.environ.get("DEYE_RETROSPECTIVE_ENABLED") != "true":
        print("Retrospective analysis is disabled.")
        return 0
    now = datetime.now(MADRID).date()
    try:
        day = date.fromisoformat(args.date) if args.date else now - timedelta(days=1)
        if str(day) != (args.date or str(day)) or day >= now:
            raise ValueError("DATE_INVALID_OR_INCOMPLETE")
    except ValueError:
        print("Retrospective analysis failed: DATE_INVALID_OR_INCOMPLETE.")
        return 1

    started = monotonic()
    store = None
    try:
        store = GitHubPrivateStore(os.environ.get("DEYE_DATA_REPOSITORY"),
                                   os.environ.get("DEYE_DATA_TOKEN"),
                                   public_repository=os.environ.get("GITHUB_REPOSITORY"))
        status = run(store, day, dry_run=dry_run)
    except PrivateStoreError as error:
        print(f"Retrospective analysis failed after {monotonic() - started:.1f} s: {error}")
        return 1
    except Exception:
        print(f"Retrospective analysis failed after {monotonic() - started:.1f} s. Private details suppressed.")
        return 1
    finally:
        if store is not None:
            store.close()
    print(f"Deye retrospective analysis {status} in {monotonic() - started:.1f} s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
