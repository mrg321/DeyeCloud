"""Read-only simulation of six recurring Deye TOU periods."""

from bisect import bisect_right
from dataclasses import dataclass, replace
from math import ceil
import re

EPS = 1e-9
# SOC points of slack at the evening checkpoint: the required SOC is derived
# from estimated load and PV, so chasing a fraction of a point would force
# grid charging for a negligible amount of peak energy.
EVENING_SOC_TOLERANCE = 1.0


@dataclass(frozen=True, order=True)
class Period:
    hour: int
    soc: int
    grid: bool
    power: int

    def record(self):
        return {"time": f"{self.hour:02d}00", "soc": self.soc,
                "enableGridCharge": self.grid, "power": self.power}


def read_periods(snapshot):
    params = snapshot.get("parameters", {})
    tou = params.get("deye_read_tou") or {}
    data = tou.get("data") or {}
    rows = data.get("timeUseSettingItems")
    if (tou.get("status") != "available" or data.get("touAction") != "on"
            or not isinstance(rows, list) or len(rows) != 6):
        raise ValueError("TOU_UNAVAILABLE")
    periods = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("time"), str)
                or not re.fullmatch(r"(?:[01][0-9]|2[0-3])00", row["time"])
                or type(row.get("soc")) is not int or not 0 <= row["soc"] <= 100
                or type(row.get("power")) is not int or row["power"] <= 0
                or row.get("enableGeneration") is not False
                or type(row.get("enableGridCharge")) is not bool):
            raise ValueError("UNSUPPORTED_TOU_PERIOD")
        periods.append(Period(int(row["time"][:2]), row["soc"], row["enableGridCharge"], row["power"]))
    starts = [period.hour for period in periods]
    if starts != sorted(set(starts)):
        raise ValueError("UNORDERED_TOU_PERIODS")
    return tuple(periods)


def model_limits(snapshot, config):
    battery = (snapshot.get("parameters", {}).get("deye_read_battery_settings") or {})
    data = battery.get("data") or {}
    shutdown, low, charge, discharge = (data.get(key) for key in (
        "battShutDownCapacity", "battLowCapacity", "maxChargeCurrent", "maxDischargeCurrent"))
    if (battery.get("status") != "available"
            or any(type(value) is not int for value in (shutdown, low, charge, discharge))
            or not 0 <= shutdown <= low < 100 or min(charge, discharge) <= 0):
        raise ValueError("BATTERY_LIMITS_UNAVAILABLE")
    floor = max(config["reserve_soc"], config["backup_reserve_soc"], low + 1,
                config["reserve_soc"] + 100 * config["backup_autonomy_kwh"] /
                (config["battery_usable_kwh"] * config["discharge_efficiency"]))
    if floor > 100:
        raise ValueError("BACKUP_RESERVE_INFEASIBLE")
    voltage = config["tou_minimum_battery_voltage"]
    return floor, min(config["battery_kw"], charge * voltage / 1000), min(
        config["battery_kw"], discharge * voltage / 1000)


@dataclass(frozen=True)
class Hour:
    stamp: str
    hour: int
    load: float
    pv: float
    price: float
    band: str
    duration: float = 1
    load_shares: tuple[float, ...] = ()


def hourly_steps(shares):
    shares = shares or (1.,)
    duration = 1 / len(shares)
    return ((share, duration, index == len(shares) - 1) for index, share in enumerate(shares))


def simulate(hours, periods, initial, limits, cfg, *, detail=False, checkpoint=None,
             evening_checkpoint=None):
    capacity = cfg["battery_usable_kwh"]
    eta_c, eta_d = cfg["charge_efficiency"], cfg["discharge_efficiency"]
    floor, charge_kw, discharge_kw = limits
    energy = capacity * initial / 100
    starts = [period.hour for period in periods]
    result = dict.fromkeys(("net_cost_eur", "import_cost_eur", "export_credit_eur", "load_kwh", "pv_kwh",
                            "direct_pv_kwh", "solar_charge_kwh", "grid_charge_kwh", "discharge_kwh",
                            "import_kwh", "export_kwh", "curtailed_kwh", "loss_kwh", "peak_import_kwh"), 0.)
    curve = []
    minimum = initial
    minimum_end = 100.
    checkpoint_soc = initial if checkpoint == 0 else None
    evening_soc = initial if evening_checkpoint == 0 else None
    steps = ((index, row, share, fraction, last) for index, row in enumerate(hours, 1)
             for share, fraction, last in hourly_steps(row.load_shares))
    for index, row, share, fraction, last in steps:
        period = periods[bisect_right(starts, row.hour) - 1]
        start_soc = 100 * energy / capacity
        target = capacity * max(floor, period.soc) / 100
        load, pv, duration = row.load * share, row.pv * fraction, row.duration * fraction
        direct = min(load, pv)
        demand, surplus = load - direct, pv - direct
        headroom = charge_kw * duration
        solar = min(surplus, headroom, max(0., capacity - energy) / eta_c)
        energy += solar * eta_c
        discharge = min(demand, min(discharge_kw, period.power / 1000) * duration,
                        max(0., energy - target) * eta_d)
        energy -= discharge / eta_d
        grid = 0.
        if period.grid and discharge <= EPS:
            grid = min(max(0., target - energy) / eta_c, headroom - solar,
                       max(0., cfg["grid_kw"] * duration - demand))
        energy += grid * eta_c
        imported = demand - discharge + grid
        exported = min(surplus - solar, cfg["tou_export_limit_kw"] * duration)
        credit = exported * (cfg["export_price"] if cfg["tou_credit_export"] else 0.)
        cost = imported * row.price
        loss = (solar + grid) * (1 - eta_c) + discharge * (1 / eta_d - 1)
        end_soc = 100 * energy / capacity
        minimum = min(minimum, end_soc)
        if last:
            minimum_end = min(minimum_end, end_soc)
            if index == checkpoint:
                checkpoint_soc = end_soc
            if index == evening_checkpoint:
                evening_soc = end_soc
        for key, value in zip(result, (cost - credit, cost, credit, load, pv, direct, solar, grid,
                                       discharge, imported, exported, surplus - solar - exported, loss,
                                       imported if row.band == "peak" else 0.)):
            result[key] += value
        if detail:
            if not curve or curve[-1]["hour"] != row.stamp:
                curve.append({"hour": row.stamp, "soc_start": start_soc, "band": row.band, "price": row.price})
            hour = curve[-1]
            hour["soc_end"] = end_soc
            for key, value in (("load_kwh", load), ("pv_kwh", pv), ("import_kwh", imported),
                               ("export_kwh", exported), ("direct_pv_kwh", direct), ("solar_charge_kwh", solar),
                               ("grid_charge_kwh", grid), ("discharge_kwh", discharge), ("loss_kwh", loss),
                               ("cost_eur", cost - credit)):
                hour[key] = hour.get(key, 0.) + value
    # Value usable energy at configured replacement cost. Keep invoice estimate separate.
    terminal_price = cfg["tou_terminal_eur_per_kwh"]
    if terminal_price is None:
        terminal_price = cfg["prices"]["valley"]
    terminal = max(0., energy - floor * capacity / 100) * terminal_price
    return {**result, "final_soc": 100 * energy / capacity, "minimum_soc": minimum,
            "minimum_hour_end_soc": minimum_end,
            "terminal_value_eur": terminal, "objective_eur": result["net_cost_eur"] - terminal,
            **({"hours": curve} if detail else {}),
            **({"night_end_soc": checkpoint_soc} if checkpoint is not None else {}),
            **({"evening_soc": evening_soc} if evening_checkpoint is not None else {})}


def tariff_boundaries(hours, config):
    if not hours:
        return set()
    first_day = hours[0].stamp[:10]
    return {start for start, _, _ in config["weekday_periods"]} if any(
        row.stamp[:10] == first_day and row.band != "valley" for row in hours) else set()


def optimize(hours, current, initial, limits, cfg, *, night_hours, stress_hours_profiles=(),
             checkpoint=None, required_soc=None, evening_checkpoint=None,
             evening_required_soc=None, revision=None):
    """Coordinate search from current, tariff and night-only configurations.

    When evening_checkpoint and evening_required_soc are given, reaching that
    SOC at the evening checkpoint (start of the evening peak) in both the
    central scenario and the adverse one (load up, PV down) is a constraint
    ranked ahead of cost, like the night checkpoint. Stress profiles are not
    part of that constraint.
    """
    if (evening_checkpoint is None) != (evening_required_soc is None):
        raise ValueError("EVENING_CONSTRAINT_INCOMPLETE")
    scenarios = [hours] + [
        [replace(row, load=row.load * (1 + load * cfg["load_uncertainty"]),
                 pv=row.pv * (1 + sun * cfg["pv_uncertainty"])) for row in hours]
        for load in (-1, 1) for sun in (-1, 1)]
    # Scenario order above: central, then (load, sun) in (-1,-1), (-1,1),
    # (1,-1), (1,1). The adverse scenario for the evening is load up, PV down.
    adverse_index = 3
    scenarios.extend([replace(row, pv=row.pv * (1 - cfg["pv_uncertainty"])) for row in profile]
                     for profile in stress_hours_profiles)
    minimum = ceil(max(limits[0], cfg["verified_device_minimum_soc"] or 0))
    night_minimum = ceil(max(minimum, cfg["minimum_night_soc"] if required_soc is None else required_soc))
    targets = sorted({minimum, night_minimum, 100, *cfg["targets"]})
    cache = {}

    def evaluate(plan):
        if plan not in cache:
            cache[plan] = [simulate(rows, plan, initial, limits, cfg, checkpoint=checkpoint,
                                    evening_checkpoint=evening_checkpoint)
                           for rows in scenarios]
        return cache[plan]

    def night_soc(plan):
        return min(row["night_end_soc"] for row in evaluate(plan))

    must_raise = checkpoint is not None and night_soc(current) + EPS < required_soc

    def evening_soc(plan):
        outcomes = evaluate(plan)
        return min(outcomes[0]["evening_soc"], outcomes[adverse_index]["evening_soc"])

    def evening_deficit(plan):
        if evening_checkpoint is None:
            return 0.
        return max(0., evening_required_soc - EVENING_SOC_TOLERANCE - evening_soc(plan))

    must_raise_evening = evening_deficit(current) > EPS

    def score(plan):
        outcome = evaluate(plan)[0]
        cost = outcome["net_cost_eur"] if must_raise else outcome["objective_eur"]
        deficit = max(0., required_soc - night_soc(plan) - EPS) if must_raise else 0.
        return (evening_deficit(plan), deficit, round(cost, 8), outcome["grid_charge_kwh"],
                outcome["loss_kwh"], outcome["peak_import_kwh"], -outcome["solar_charge_kwh"],
                sum(a != b for a, b in zip(current, plan)), plan)

    reference = evaluate(current)
    peak_hours = {row.hour for row in hours if row.band == "peak"}
    tariff = [start for start, _, _ in cfg["weekday_periods"]]
    required_starts = tariff_boundaries(hours, cfg)
    if len(required_starts) > len(current):
        raise ValueError("TOU_TARIFF_PERIODS_EXCEED_SLOTS")

    def aligned(plan):
        return required_starts.issubset(period.hour for period in plan)

    must_align = not aligned(current)

    def peak_charge_windows(plan):
        return {hour for hour in peak_hours if plan[bisect_right(
            [period.hour for period in plan], hour) - 1].grid}

    def operational_failure(plan):
        if not aligned(plan):
            return "TOU_TARIFF_ALIGNMENT_REQUIRED"
        if any(period.soc < minimum for period in plan):
            return "TOU_TARGET_BELOW_RESERVE"
        if peak_charge_windows(plan) - peak_charge_windows(current):
            return "TOU_NEW_PEAK_GRID_CHARGE"
        outcomes = evaluate(plan)
        # A measured SOC can already be below reserve. Only consider plans
        # that recover it within the first modeled hour without discharging.
        if min(row["minimum_hour_end_soc"] for row in outcomes) + EPS < limits[0]:
            return "TOU_RESERVE_UNREACHABLE"
        if checkpoint is not None:
            if night_hours:
                last_period = bisect_right([p.hour for p in plan], max(night_hours)) - 1
                if plan[last_period].soc < night_minimum:
                    return "TOU_NIGHT_TARGET_TOO_LOW"
            if night_soc(plan) + EPS < required_soc:
                return "TOU_NIGHT_SOC_UNREACHABLE"
        if evening_deficit(plan) > EPS:
            return "TOU_EVENING_SOC_UNREACHABLE"
        return None

    if revision is not None:
        failure = operational_failure(revision)
        if failure:
            raise ValueError(failure)
        return {**evaluate(revision)[0], "worst_night_soc": night_soc(revision),
                **({"worst_evening_soc": evening_soc(revision)}
                   if evening_checkpoint is not None else {})}

    def eligible(plan):
        if plan == current:
            return not must_raise and not must_align and not must_raise_evening
        if operational_failure(plan):
            return False
        if must_raise or must_align or must_raise_evening:
            return True
        outcomes = evaluate(plan)
        savings = [a["objective_eur"] - b["objective_eur"] for a, b in zip(reference, outcomes)]
        avoided = [a["grid_charge_kwh"] - b["grid_charge_kwh"] for a, b in zip(reference, outcomes)]
        invoice_savings = [a["net_cost_eur"] - b["net_cost_eur"] for a, b in zip(reference, outcomes)]
        return (min(savings) >= cfg["minimum_saving_eur"] and min(savings) > EPS
                or min(avoided) + EPS >= cfg["minimum_avoided_grid_charge_kwh"]
                and min(savings) >= -EPS and min(invoice_savings) >= -EPS)

    starts = [p.hour for p in current]
    seeds = {current} if aligned(current) else set()
    if required_starts:
        extra_count = len(current) - len(required_starts)
        if extra_count == 1:
            # Seed each band that can contain the sixth TOU period. Search can
            # move that extra start inside the band without crossing a tariff.
            extras = []
            for left, right in zip(tariff, [*tariff[1:], 24]):
                if right - left > 1:
                    split = next((hour for hour in starts if left < hour < right), (left + right) // 2)
                    extras.append({split})
        else:
            available = dict.fromkeys([*starts, *range(24)])
            optional = [hour for hour in available if hour not in required_starts]
            extras = [set(optional[:extra_count])]
        for extra in extras:
            seeds.add(tuple(replace(current[bisect_right(starts, hour) - 1], hour=hour)
                            for hour in sorted(required_starts | extra)))
    elif len(tariff) == 6:
        seeds.add(tuple(replace(p, hour=hour) for p, hour in zip(current, tariff)))

    night_plans = {current}
    for base in (seeds if required_starts else {current}):
        boundaries = [p.hour for p in base]
        indices = {bisect_right(boundaries, hour) - 1 for hour in night_hours}
        active_hours = {hour for hour in range(24) if bisect_right(boundaries, hour) - 1 in indices}
        if active_hours == night_hours:
            for soc in targets:
                if soc >= night_minimum:
                    night_plans.add(tuple(replace(p, soc=soc, grid=True) if i in indices else p
                                           for i, p in enumerate(base)))
    night = min(filter(eligible, night_plans), key=score, default=current)
    if aligned(night):
        seeds.add(night)
    candidates = {current, *seeds, *night_plans}

    def neighbors(plan, i):
        p = plan[i]
        previous = plan[i - 1].hour + 1 if i else 0
        following = plan[i + 1].hour if i < 5 else 24
        if p.hour in required_starts:
            hours_to_try = (p.hour,)
        elif required_starts:
            hours_to_try = range(previous, following)
        else:
            hours_to_try = sorted({p.hour, p.hour - 1, p.hour + 1, *tariff})
        for hour in hours_to_try:
            if previous <= hour < following:
                for soc in targets:
                    if soc < minimum:
                        continue
                    for grid in (False, True):
                        changed = plan[:i] + (replace(p, hour=hour, soc=soc, grid=grid),) + plan[i + 1:]
                        if grid:
                            end = changed[(i + 1) % 6].hour
                            covered = {(hour + offset) % 24 for offset in range((end - hour) % 24)}
                            if covered & peak_hours:
                                continue
                        yield changed

    for seed in sorted(seeds):
        plan = seed
        for sweep in range(cfg["tou_search_passes"]):
            previous = plan
            indices = range(6) if sweep % 2 == 0 else range(5, -1, -1)
            for i in indices:
                options = set(neighbors(plan, i)) | {plan}
                candidates.update(options)
                plan = min(options, key=score)
            if plan == previous:
                break
    full = min(filter(eligible, candidates), key=score, default=current)
    plans = {"current": current, "night": night, "full": full}
    constraints = {}
    if checkpoint is not None:
        constraints["night_soc"] = {
            "minimum_soc": required_soc,
            "current_soc": reference[0]["night_end_soc"],
            "proposed_soc": evaluate(full)[0]["night_end_soc"],
            "current_worst_soc": night_soc(current),
            "proposed_worst_soc": night_soc(full),
            "status": ("unreachable" if full == current else "requires_change") if must_raise else "met",
        }
    if evening_checkpoint is not None:
        constraints["evening_soc"] = {
            "minimum_soc": evening_required_soc,
            "tolerance_soc": EVENING_SOC_TOLERANCE,
            "current_soc": reference[0]["evening_soc"],
            "proposed_soc": evaluate(full)[0]["evening_soc"],
            "current_worst_soc": evening_soc(current),
            "proposed_worst_soc": evening_soc(full),
            "status": (("unreachable" if full == current else "requires_change")
                       if must_raise_evening else "met"),
        }
    return plans, len(cache), constraints


def comparison(hours, current, initial, limits, config, *, night_hours, stress_hours_profiles=(),
               checkpoint=None, required_soc=None, evening_checkpoint=None,
               evening_required_soc=None):
    plans, evaluated, constraints = optimize(
        hours, current, initial, limits, config, night_hours=night_hours,
        stress_hours_profiles=stress_hours_profiles, checkpoint=checkpoint, required_soc=required_soc,
        evening_checkpoint=evening_checkpoint, evening_required_soc=evening_required_soc)
    results = {}
    for name, periods in plans.items():
        results[name] = {"periods": [period.record() for period in periods],
                         **simulate(hours, periods, initial, limits, config, detail=True,
                                    checkpoint=checkpoint, evening_checkpoint=evening_checkpoint)}
    baseline = results["current"]
    for result in results.values():
        for key in ("net_cost_eur", "objective_eur", "peak_import_kwh", "grid_charge_kwh", "loss_kwh"):
            result["avoided_" + key] = baseline[key] - result[key]
        result["saving_vs_night_eur"] = results["night"]["net_cost_eur"] - result["net_cost_eur"]
        result["adjusted_saving_vs_night_eur"] = results["night"]["objective_eur"] - result["objective_eur"]
        result["soc_at_18"] = next((row["soc_start"] for row in result["hours"]
                                    if row["hour"][11:16] == "18:00"), None)
        result["soc_at_22"] = next((row["soc_start"] for row in result["hours"]
                                    if row["hour"][11:16] == "22:00"), None)
    required = tariff_boundaries(hours, config)
    alignment = {
        "required_starts": [f"{hour:02d}00" for hour in sorted(required)],
        "current_aligned": required.issubset(period.hour for period in current),
        "proposed_aligned": required.issubset(period.hour for period in plans["full"]),
    }
    return {"strategies": results, "evaluated_plans": evaluated, "tariff_alignment": alignment,
            **constraints}
