"""Replay a reviewer-selected TOU plan with the original simulation inputs."""

import re

from deye_tou import Hour, Period, optimize


EDIT = re.compile(r"/deye (?:edit|editar) (\d{4}-\d{2}-\d{2}) ([a-f0-9]{64})(?: ([^\r\n]+))?")
SLOT = re.compile(r"([1-6]):(100|[1-9]?[0-9]|-):(on|off|-)")

REASONS = {
    "INVALID_EDIT": "Usa periodo:SOC:on/off, con periodos del 1 al 6 sin duplicados. Usa - para conservar un valor.",
    "REVISION_INPUTS_UNAVAILABLE": "La propuesta no dispone de los datos originales necesarios para repetir la simulación.",
    "UNCHANGED_PLAN": "Los valores indicados no cambian el plan propuesto.",
    "UNSAFE_TOU_PLAN": "El plan coincide con Deye o no tiene una reserva operativa verificable.",
    "TOU_TARIFF_ALIGNMENT_REQUIRED": "El horario debe respetar los límites tarifarios.",
    "TOU_TARGET_BELOW_RESERVE": "Hay un objetivo SOC por debajo de la reserva operativa.",
    "TOU_NEW_PEAK_GRID_CHARGE": "El plan añade una ventana de carga de red en punta.",
    "TOU_RESERVE_UNREACHABLE": "El SOC cae por debajo de la reserva operativa en algún escenario.",
    "TOU_NIGHT_TARGET_TOO_LOW": "El objetivo del último periodo nocturno es inferior al mínimo exigido.",
    "TOU_NIGHT_SOC_UNREACHABLE": "La simulación no alcanza el SOC nocturno mínimo en todos los escenarios.",
    "TOU_EVENING_SOC_UNREACHABLE": "La simulación no alcanza a las 18:00 el SOC necesario para la punta de tarde en el escenario central y el adverso.",
    "INVALID_TOU_PERIOD": "Algún periodo incumple los límites de escritura del inversor.",
    "TOU_BASELINE_CHANGED": "La configuración de referencia de Deye ha cambiado.",
}

METRICS = ("net_cost_eur", "night_end_soc", "worst_night_soc", "peak_import_kwh")


def edit_periods(periods, arguments):
    proposed = [dict(row) for row in periods]
    seen = set()
    for token in (arguments or "").split():
        match = SLOT.fullmatch(token)
        if not match:
            raise ValueError("INVALID_EDIT")
        slot, soc, grid = match.groups()
        if slot in seen or (soc, grid) == ("-", "-"):
            raise ValueError("INVALID_EDIT")
        seen.add(slot)
        row = proposed[int(slot) - 1]
        if soc != "-":
            row["soc"] = int(soc)
        if grid != "-":
            row["enableGridCharge"] = grid == "on"
    if not seen:
        raise ValueError("INVALID_EDIT")
    if proposed == periods:
        raise ValueError("UNCHANGED_PLAN")
    return proposed


def simulate_revision(inputs, current, revised):
    if inputs is None:
        raise ValueError("REVISION_INPUTS_UNAVAILABLE")
    current, revised = (
        tuple(Period(int(row["time"][:2]), row["soc"], row["enableGridCharge"], row["power"])
              for row in rows)
        for rows in (current, revised)
    )
    outcome = optimize([Hour(**row) for row in inputs["hours"]], current,
                       inputs["initial"], inputs["limits"], inputs["config"],
                       night_hours=set(inputs["night_hours"]),
                       stress_hours_profiles=[[Hour(**row) for row in profile]
                                              for profile in inputs["stress_hours"]],
                       checkpoint=inputs["checkpoint"], required_soc=inputs["required_soc"],
                       evening_checkpoint=inputs.get("evening_checkpoint"),
                       evening_required_soc=inputs.get("evening_required_soc"),
                       revision=revised)
    return {key: outcome[key] for key in METRICS}
