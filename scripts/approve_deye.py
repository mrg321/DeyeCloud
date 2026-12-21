"""Record decisions about private Deye recommendations. No inverter client."""

from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re

import requests

from collect_deye_daily import CollectionError
from deye_history_quality import MADRID
from deye_private_store import GitHubPrivateStore, canonical
from deye_revision import EDIT, REASONS, edit_periods, simulate_revision
from deye_tou import read_periods
from deye_tou_write import apply_approved, execution_binding
from deye_control import DeyeControlClient


COMMAND = re.compile(r"/deye (approve|reject|cancel) (\d{4}-\d{2}-\d{2}) ([a-f0-9]{64})")
SHORT_COMMAND = re.compile(r"/deye (approve|reject|cancel|edit)(?: ([^\r\n]+))?")
ISSUE_TITLE = re.compile(r"Deye · (\d{4}-\d{2}-\d{2}) · ([a-f0-9]{16})")
PROPOSAL_PATH = re.compile(r"approvals/proposals/(\d{4}-\d{2}-\d{2})/([a-f0-9]{64})\.json")
DECISIONS = {"approve": "approved", "reject": "rejected", "cancel": "cancelled"}
UTC = timezone.utc


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def proposal_path(day, identity):
    return f"approvals/proposals/{day}/{identity}.json"


def decision_path(day, identity):
    return f"approvals/decisions/{day}/{identity}.json"


def parse_command(body):
    if match := COMMAND.fullmatch(body):
        return (*match.groups(), None)
    if match := EDIT.fullmatch(body):
        return ("edit", *match.groups())
    if (match := SHORT_COMMAND.fullmatch(body)) and (match[1] == "edit" or match[2] is None):
        return (match[1], None, None, match[2])
    return None


def resolve_proposal(store, issue, day, identity):
    if identity is not None:
        return day, identity
    title = ISSUE_TITLE.fullmatch(issue.get("title") or "")
    if not title:
        return None
    day, prefix = title.groups()
    # The title only narrows the search. The private proposal binds the issue number.
    matches = []
    for path in store.entries:
        if path.startswith(f"approvals/proposals/{day}/{prefix}") and (match := PROPOSAL_PATH.fullmatch(path)):
            if store.read(path)["issue"] == issue["number"]:
                matches.append(match.groups())
    return matches[0] if len(matches) == 1 else None


def command_text(payload, identity, command):
    suffix = "" if payload.get("short_commands") else f" {payload['date']} {identity}"
    return f"/deye {command}{suffix}"


def expiry(day, cutoff):
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cutoff):
        raise ValueError("INVALID_CUTOFF")
    local_day = date.fromisoformat(day) - timedelta(days=1)
    local = datetime.combine(local_day, time.fromisoformat(cutoff), MADRID)
    # Reject ambiguous or skipped wall times rather than guessing a DST boundary.
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("AMBIGUOUS_CUTOFF")
    return local


def auto_apply_minutes(raw):
    if not re.fullmatch(r"[0-9]{1,4}", raw):
        raise ValueError("INVALID_AUTO_APPLY_MINUTES")
    return int(raw)


def schedule_auto_apply(store, day, repository, job_id, api_key, now):
    current = store.read(f"approvals/current/{day}.json") or {}
    identity = current.get("proposal_id")
    if not identity or decision_path(day, identity) in store.entries:
        return
    record = store.read(proposal_path(day, identity))
    payload = record["payload"]
    if not (minutes := payload.get("auto_apply_minutes")):
        return
    issue = store._request("GET", f"/issues/{record['issue']}")
    if issue["state"] != "open":
        return
    due = datetime.fromisoformat(issue["created_at"]).astimezone(UTC) + timedelta(minutes=minutes)
    if due <= now:
        return
    run_at = due.replace(second=0, microsecond=0)
    if run_at < due:
        run_at += timedelta(minutes=1)
    if run_at >= datetime.fromisoformat(payload["expires_at"]):
        return
    if not re.fullmatch(r"[1-9][0-9]*", job_id):
        raise ValueError("INVALID_AUTO_APPLY_CRON_JOB")
    url = f"https://api.cron-job.org/jobs/{job_id}"
    headers = {"Authorization": f"Bearer {api_key}"}
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(url, headers=headers, timeout=(5, 15), allow_redirects=False)
        if response.status_code != 200:
            raise ValueError("AUTO_APPLY_CRON_LOOKUP_FAILED")
        job = response.json()["jobDetails"]
        if (job["url"] != f"https://api.github.com/repos/{repository}/dispatches"
                or job["requestMethod"] != 1
                or json.loads(job["extendedData"]["body"]) != {"event_type": "deye-auto-apply"}):
            raise ValueError("WRONG_AUTO_APPLY_CRON_JOB")
        response = session.patch(url, headers=headers, timeout=(5, 15), allow_redirects=False,
                                 json={"job": {"enabled": True, "schedule": {
                                     "timezone": "UTC", "expiresAt": int(run_at.strftime("%Y%m%d%H%M59")),
                                     "hours": [run_at.hour], "minutes": [run_at.minute],
                                     "mdays": [run_at.day], "months": [run_at.month], "wdays": [-1],
                                 }}})
        if response.status_code != 200:
            raise ValueError("AUTO_APPLY_CRON_UPDATE_FAILED")
    print("Automatic execution scheduled for", run_at.astimezone(MADRID).isoformat())


def reviewer_ids(raw):
    identities = json.loads(raw)
    if (type(identities) is not list or not 1 <= len(identities) <= 10
            or any(type(value) is not int or value <= 0 for value in identities)
            or len(set(identities)) != len(identities)):
        raise ValueError("INVALID_REVIEWERS")
    return set(identities)


def issue_text(payload, identity, report, *, sort_write_keys=True):
    if "revision_sha256" in payload:
        return revision_issue_text(payload, identity, report["revision"])
    if payload["schema_version"] == 2:
        return tou_issue_text(payload, identity, report["tou_simulation"], report["forecast"],
                              sort_write_keys=sort_write_keys)
    result, forecast = report["recommendation"], report["forecast"]

    def value(record, key, suffix=""):
        number = record.get(key)
        return f"{number:.2f}{suffix}" if type(number) in (float, int) else "No disponible"

    targets = payload["current_targets"]
    baseline = " / ".join(f"{target} %" for target in targets) if targets else "No disponible"
    explanation = str(result.get("explanation") or "").replace("@", "＠").replace("<", "&lt;")
    body = [
        f"**Fecha objetivo:** {payload['date']}",
        f"**SOC actual:** {value(result, 'current_soc', ' %')}",
        f"**TOU actual a las 00:00 / 05:00:** {baseline}",
        f"**SOC recomendado:** {value(result, 'recommended_soc', ' %')}",
        f"**Sol efectivo:** {value(forecast, 'sunshine_hours', ' h')}",
        f"**Producción FV:** {value(forecast, 'pv_kwh', ' kWh')}" + pv_forecast_explanation(forecast),
        f"**Consumo previsto:** {value(result, 'expected_load_kwh', ' kWh')}"
        + consumption_explanation(forecast, result.get("expected_load_kwh")),
        f"**Aporte de batería 08:00–24:00:** {value(result, 'expected_battery_output_08_24_kwh', ' kWh')}",
        f"**Ahorro estimado:** {value(result, 'estimated_saving_eur', ' EUR')}",
        f"**Confianza:** {result['confidence']}",
        f"**Hora límite (Madrid):** {payload['expires_at']}",
        explanation,
    ]
    if result.get("gross_saving_eur") is not None:
        body.insert(12, f"Mejor SOC por coste: {value(result, 'optimal_soc', ' %')}. "
                    f"Ahorro bruto: {result['gross_saving_eur']:.6f} EUR. "
                    f"Mínimo exigido: {result['minimum_saving_eur']:.6f} EUR.")
    if "lower_targets_verified" in result:
        body.insert(12, f"**Reserva operativa:** {value(result, 'reserve_soc', ' %')} · "
                    f"**Mínimo nocturno permitido:** {value(result, 'minimum_allowed_soc', ' %')}.")
    if "night_soc" in result:
        body.insert(12, night_soc_text(result["night_soc"]))
    if "first_tariff_periods" in result:
        body[12:12] = first_tariff_periods_text(result["first_tariff_periods"])
    if payload["actionable"]:
        body += ["Comenta exactamente uno de estos comandos:", "~~~text",
                 *(command_text(payload, identity, command) for command in DECISIONS), "~~~"]
    else:
        body.append("Informe informativo. Esta recomendación no solicita un cambio.")
    return "\n\n".join(body[:12]) + "\n\n" + "\n".join(body[12:])


def pv_forecast_explanation(forecast):
    # Older reports must still render exactly as they did when their issue was created.
    if "models" in forecast:
        names = {"icon_eu": "ICON-EU", "ecmwf_ifs": "ECMWF IFS"}
        parts = []
        for key, name in names.items():
            estimate = forecast["models"].get(key)
            hours = f"{estimate['irradiation_kwh_m2']:.2f} h" if estimate else "no disponible"
            parts.append(f"{name} {hours}")
        losses = forecast["pv_model"]["pv_losses"]
        operational = names.get(forecast.get("model"), "no disponible")
        return (f"\n\n**Horas solares pico equivalentes del día objetivo** · {' · '.join(parts)}"
                f" · Pérdidas {losses:.1%} · Modelo en producción {operational}.")
    model = forecast.get("pv_model")
    if model is None:
        return ""
    minutes = round(forecast["sunshine_hours"] * 60)
    hours, minutes = divmod(minutes, 60)
    irradiation = f"{forecast['irradiation_kwh_m2']:.4f}".replace(".", ",")
    return (
        f"\n\n**Sol previsto para el día objetivo:** {hours} h {minutes:02d} min. "
        f"Open-Meteo prevé {irradiation} kWh/m² de irradiación diaria sobre los paneles "
        f"({model['tilt']:g}° de inclinación y {model['azimuth']:g}° de acimut). "
        f"Esa irradiación equivale a {irradiation} horas solares pico al dividirla "
        f"por la irradiancia de referencia de 1 kW/m². "
        f"La producción FV del día se calcula multiplicando esas horas por la potencia "
        f"nominal de {model['pv_kwp']:g} kWp y por el factor (1 − {model['pv_losses']:.2%}), "
        f"lo que da **{forecast['pv_kwh']:.2f} kWh**."
    )


def consumption_explanation(forecast, load):
    if "models" not in forecast or load is None:
        return ""
    return ("\n\nEl consumo se estima con perfiles horarios de Deye de días comparables "
            "y un total diario basado en la mediana ponderada, con más peso para los días recientes.")


def night_soc_text(night):
    band = {"valley": "valle", "flat": "llano", "peak": "punta"}.get(night["next_band"], "sin tarifa disponible")
    hour = "00:00 del día siguiente" if night["hour"] == 24 else f"{night['hour']:02d}:00"
    message = (f"**SOC a las {hour} (tarifa {band}):** mínimo {night['minimum_soc']:g} % · "
               f"vigente {night['current_soc']:.1f} % · alternativa {night['proposed_soc']:.1f} %.")
    if night["status"] == "unreachable":
        return message + " Ninguna alternativa evaluada alcanza el mínimo en todos los escenarios."
    if night["status"] == "requires_change":
        return message + " El plan vigente no alcanza el mínimo en todos los escenarios."
    return message


def evening_soc_text(evening):
    message = (f"**SOC a las 18:00 (inicio de la punta de tarde):** necesario "
               f"{evening['minimum_soc']:.1f} % · vigente {evening['current_soc']:.1f} % "
               f"(adverso {evening['current_worst_soc']:.1f} %) · alternativa "
               f"{evening['proposed_soc']:.1f} % (adverso {evening['proposed_worst_soc']:.1f} %).")
    if evening["status"] == "unreachable":
        return message + " Ninguna alternativa evaluada alcanza el SOC necesario a las 18:00."
    if evening["status"] == "requires_change":
        return message + " El plan vigente no alcanza el SOC necesario a las 18:00."
    return message


def first_tariff_periods_text(summary):
    lines = []
    for band, label in (("flat", "llano"), ("peak", "punta")):
        period = summary.get(band)
        if period:
            lines.append(f"**Primer tramo {label} ({period['start']:02d}:00–{period['end']:02d}:00):** "
                         f"consumo previsto {period['load_kwh']:.2f} kWh · "
                         f"generación FV prevista {period['pv_kwh']:.2f} kWh.")
    if "flat_start_soc" in summary:
        lines.append(f"**SOC teórico al inicio del primer llano:** {summary['flat_start_soc']:.1f} % "
                     "para cubrir ese tramo, incluida la reserva de batería.")
    if "peak_extra_soc" in summary:
        extra = summary["peak_extra_soc"]
        total = summary["flat_start_soc"] + extra
        lines.append(f"**SOC adicional al inicio del primer llano para cubrir también el primer punta:** "
                     f"+{extra:.1f} puntos porcentuales ({total:.1f} % en total).")
    return ["", *lines, ""] if lines else []


def tou_issue_text(payload, identity, result, forecast, *, sort_write_keys=True):
    execution = payload.get("execution_enabled") is True
    title = "Aplicación TOU" if execution else "Simulación TOU"
    description = ("Aprobar autoriza el envío del JSON mostrado al inversor indicado."
                   if execution else
                   "La aprobación registra una revisión de la simulación. La ejecución está deshabilitada.")
    lines = [f"**{title} · {payload['date']}**", "", description,
             f"Caduca {payload['expires_at']} · confianza {result['confidence']}"]
    if "night_soc" in result:
        lines += ["", night_soc_text(result["night_soc"])]
    if "evening_soc" in result:
        lines += ["", evening_soc_text(result["evening_soc"])]
    lines += first_tariff_periods_text(result.get("first_tariff_periods", {}))
    strategies = result.get("strategies")
    if strategies:
        lines += ["", f"SOC medido {result['current_soc']:.1f} % · "
                  f"SOC proyectado a medianoche {result['estimated_midnight_soc']:.1f} % · "
                  f"horizonte {result['horizon']['hours']} h",
                  "", "| Estrategia | Coste neto | Carga red | Compra punta | SOC 18 h | SOC 22 h | SOC final |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for key, name in (("current", "Vigente"), ("night", "Nocturna"), ("full", "Completa")):
            row = strategies[key]
            lines.append(f"| {name} | {row['net_cost_eur']:.2f} € | {row['grid_charge_kwh']:.2f} kWh | "
                         f"{row['peak_import_kwh']:.2f} kWh | {row['soc_at_18']:.1f} % | "
                         f"{row['soc_at_22']:.1f} % | {row['final_soc']:.1f} % |")
        full, current = strategies["full"], strategies["current"]
        evening = result["evening"]
        lines += ["", f"Consumo estimado {full['load_kwh']:.2f} kWh · FV estimada {full['pv_kwh']:.2f} kWh"
                  + pv_forecast_explanation(forecast) + consumption_explanation(forecast, full["load_kwh"]),
                  f"Ahorro neto estimado {full['avoided_net_cost_eur']:.2f} € · "
                  f"ahorro ajustado por SOC final {full['avoided_objective_eur']:.2f} €",
                  f"Ahorro frente a la estrategia nocturna {full['saving_vs_night_eur']:.2f} € · "
                  f"compras en punta evitadas {full['avoided_peak_import_kwh']:.2f} kWh",
                  f"De 18:00 a 22:00 se prevén {evening['load_kwh']:.2f} kWh de consumo y "
                  f"{evening['pv_kwh']:.2f} kWh de FV. El SOC teórico inicial para cubrir el déficit es "
                  f"{evening['required_start_soc']:.1f} %.",
                  "", "| Periodo | Vigente | Propuesto | Campos que cambian |", "|---|---|---|---|"]
        changes = {row["period"]: row["reason"] for row in result["changes"]}
        for i, (before, after) in enumerate(zip(current["periods"], full["periods"])):
            def describe(periods, row):
                start, end = row["time"], periods[(i + 1) % 6]["time"]
                charge = "ON" if row["enableGridCharge"] else "OFF"
                return f"{start[:2]}:{start[2:]}–{end[:2]}:{end[2:]} · {row['soc']} % · {charge}"

            lines.append(f"| {i + 1} | {describe(current['periods'], before)} | "
                         f"{describe(full['periods'], after)} | {changes.get(i + 1, 'Igual')} |")
        lines += ["", "<details><summary>Curvas horarias estimadas</summary>", ""]
        for key, title in (("soc_end", "SOC"), ("load_kwh", "Consumo"), ("pv_kwh", "FV"),
                           ("import_kwh", "Compra"), ("price", "Precio")):
            values = [row[key] for row in full["hours"]]
            low, high = min(values), max(values)
            bars = "▁▂▃▄▅▆▇█"
            graph = "".join(bars[round(7 * (value - low) / (high - low))] if high > low else bars[0]
                            for value in values)
            lines.extend([f"{title} · {low:.3f} a {high:.3f}", "", f"`{graph}`", ""])
        lines += ["</details>"]
    if not strategies and "models" in forecast:
        lines.append(pv_forecast_explanation(forecast))
    reason = result["decision_reason"]
    if reason == "TOU_TARIFF_ALIGNMENT_REQUIRED":
        lines += ["", "El horario vigente cruza límites tarifarios. La propuesta corrige "
                  "el encaje aunque no alcance el umbral de ahorro."]
    elif reason == "TOU_TARIFF_ALIGNMENT_UNREACHABLE":
        lines += ["", "El horario vigente cruza límites tarifarios y no se encontró "
                  "un plan alineado que cumpla las comprobaciones operativas."]
    elif reason == "EVENING_SOC_REQUIRES_CHANGE":
        lines += ["", "El plan vigente no llega a las 18:00 con el SOC necesario para la "
                  "punta de tarde en el escenario central y el adverso. La propuesta lo "
                  "corrige aunque no alcance el umbral de ahorro."]
    elif reason == "EVENING_SOC_UNREACHABLE":
        lines += ["", "Ningún plan evaluado llega a las 18:00 con el SOC necesario para la "
                  "punta de tarde en el escenario central y el adverso."]
    lines += ["", reason]
    if execution:
        lines += ["", "~~~json", json.dumps(payload["write_body"], indent=2,
                                          sort_keys=sort_write_keys), "~~~"]
        if minutes := payload.get("auto_apply_minutes"):
            lines += ["", f"Si pasan {minutes} min desde la apertura sin un comando de revisión, "
                      "la propuesta se aplicará automáticamente antes de caducar."]
    if payload.get("editable_only"):
        lines += ["", "No se encontró un cambio TOU robusto. Solo se admite editar el SOC "
                  "y la carga de red (`on/off`) de los tramos."]
        if "revision_inputs" in result:
            lines += edit_instructions(payload, identity)
    elif payload["actionable"]:
        lines += ["", "~~~text", *(command_text(payload, identity, command) for command in DECISIONS), "~~~"]
        if "revision_inputs" in result:
            lines += edit_instructions(payload, identity)
    return "\n".join(lines)


def edit_instructions(payload, identity):
    return ["", "Para editar, cambia los valores del ejemplo y publica el comando en un comentario nuevo. "
            "Indica uno o varios periodos con el formato periodo:SOC:on/off. Usa `-` para conservar un valor.",
            "", "~~~text", f"{command_text(payload, identity, 'edit')} 1:60:on 2:-:off", "~~~"]


def revision_issue_text(payload, identity, revision):
    lines = [f"**Revisión TOU · {payload['date']}**", "",
             f"Caduca {payload['expires_at']}. Revisa la propuesta del issue #{revision['parent_issue']}."]
    lines += first_tariff_periods_text(revision.get("first_tariff_periods", {}))
    lines += ["", "| Periodo | Vigente en Deye | Revisado |", "|---|---|---|"]

    def describe(row):
        charge = "ON" if row["enableGridCharge"] else "OFF"
        return f"{row['time'][:2]}:{row['time'][2:]} · {row['soc']} % · {charge} · {row['power']} W"

    for index, (current, revised) in enumerate(zip(payload["current_periods"], payload["proposed_periods"]), 1):
        lines.append(f"| {index} | {describe(current)} | {describe(revised)} |")
    lines += ["", "| Simulación | Deye | Propuesta anterior | Revisión | Cambio frente a propuesta anterior |",
              "|---|---:|---:|---:|---:|"]
    for key, label, unit in (("net_cost_eur", "Coste neto", "€"),
                             ("night_end_soc", "SOC al final de la noche", "%"),
                             ("worst_night_soc", "SOC nocturno en el peor escenario", "%"),
                             ("peak_import_kwh", "Compra en punta", "kWh")):
        current, previous, revised = (revision["metrics"][name][key]
                                      for name in ("current", "previous", "revised"))
        delta_unit = "pp" if unit == "%" else unit
        lines.append(f"| {label} | {current:.2f} {unit} | {previous:.2f} {unit} | {revised:.2f} {unit} | "
                     f"{revised - previous:+.2f} {delta_unit} |")
    if payload["execution_enabled"]:
        lines += ["", "Aprobar autoriza el envío de este JSON al inversor.", "", "~~~json",
                  json.dumps(payload["write_body"], indent=2, sort_keys=True), "~~~"]
    else:
        lines += ["", "La aprobación registra la revisión de la simulación. La ejecución está deshabilitada."]
    lines += ["", "~~~text", *(command_text(payload, identity, command) for command in DECISIONS), "~~~"]
    return "\n".join(lines + edit_instructions(payload, identity))


def revision_path(day, identity):
    return f"approvals/revisions/{day}/{identity}.json"


def approval_report(store, payload, identity, report):
    if "revision_sha256" not in payload:
        return report
    revision = store.read(revision_path(payload["date"], identity))
    if (revision is None or digest(revision) != payload["revision_sha256"]
            or revision["report_sha256"] != payload["report_sha256"]
            or revision["periods"] != payload["proposed_periods"]):
        return None
    return with_revision(report, revision)


def with_revision(report, revision):
    simulation = report["tou_simulation"]
    strategies = simulation["strategies"]
    return {**report, "revision": revision, "tou_simulation": {**simulation, "strategies": {
        **strategies, "full": {**strategies["full"], "periods": revision["periods"]}}}}


def issue_body_matches(store, body, payload, identity, report):
    expected = issue_text(payload, identity, report)
    edit_command = f"\n/deye edit {payload['date']} {identity} "
    legacy = expected.replace(edit_command, f"\n/deye editar {payload['date']} {identity} ")
    if body in (expected, legacy):
        return True
    if payload.get("execution_enabled") is not True:
        return False
    # Issues emitted before stable rendering used the order in which the
    # binding built the request. Recover that exact text for pending Issues.
    try:
        binding = execution_binding(store, payload, report)
    except (CollectionError, KeyError, TypeError, ValueError):
        return False
    if any(payload.get(key) != value for key, value in binding.items()):
        return False
    legacy = {**payload, "write_body": binding["write_body"]}
    return body == issue_text(legacy, identity, report, sort_write_keys=False)


def tou_preflight(payload, snapshot):
    """Compare a fresh read supplied by the caller. No command is ever emitted."""
    try:
        periods = [period.record() for period in read_periods(snapshot)]
        if (digest(snapshot["parameters"]) != payload["snapshot_sha256"]
                or periods != payload["current_periods"]):
            return "CONFIGURATION_CHANGED"
    except (ValueError, KeyError, TypeError):
        return "CONFIGURATION_UNAVAILABLE"
    return "EXECUTION_DISABLED"


def terminal(day, identity, status, now, **actor):
    return {"schema_version": 1, "date": day, "proposal_id": identity,
            "status": status, "recorded_at": now.isoformat(), **actor}


def close_issue(store, number):
    store.verify_private()
    store._request("PATCH", f"/issues/{number}", {"state": "closed"})


def close_replaced_issue(store, number, replacement_issue):
    issue = store._request("GET", f"/issues/{number}")
    link = f"Propuesta sustituida por #{replacement_issue}."
    if issue["state"] == "closed" and issue["body"].endswith(link):
        return
    body = issue["body"] if issue["body"].endswith(link) else f"{issue['body']}\n\n{link}"
    store.verify_private()
    store._request("PATCH", f"/issues/{number}", {"state": "closed", "body": body})


def open_proposal_issue(store, day, identity, body, reviewers):
    title = f"Deye · {day} · {identity[:16]}"
    # Recover an issue created before a failed or interrupted Git transaction.
    store.verify_private()
    candidates = store._request("GET", "/issues?state=all&sort=created&direction=desc&per_page=100")
    issue = next((item for item in candidates if item.get("title") == title and item.get("body") == body
                  and item["user"]["login"] == "github-actions[bot]" and item["user"]["type"] == "Bot"), None)
    if issue is None:
        users = [store._request("GET", f"/users/{login}") for login in reviewers.values()]
        if any(user["id"] != reviewer or user["type"] != "User" for reviewer, user in zip(reviewers, users)):
            raise ValueError("REVIEWER_ID_MISMATCH")
        store.verify_private()
        issue = store._request("POST", "/issues", {"title": title, "body": body,
                                                 "assignees": [user["login"] for user in users]})
    if {assignee["id"] for assignee in issue["assignees"]} != set(reviewers):
        raise ValueError("ISSUE_ASSIGNMENT_FAILED")
    return issue


def reconcile_expiry(store, now):
    changes, issues = {}, []
    next_day = now.astimezone(MADRID).date() + timedelta(days=1)
    for path in sorted(store.entries):
        proposal_file = PROPOSAL_PATH.fullmatch(path)
        if not proposal_file:
            continue
        day, identity = proposal_file.groups()
        decision = decision_path(day, identity)
        if decision in store.entries or date.fromisoformat(day) > next_day:
            continue
        proposal = store.read(path)
        if now >= datetime.fromisoformat(proposal["payload"]["expires_at"]):
            changes[decision] = terminal(day, identity, "expired", now, issue=proposal["issue"])
            issues.append(proposal["issue"])
        if len(issues) == 10:
            break
    if changes:
        store.publish(changes)
        for number in issues:
            close_issue(store, number)
        # The store is a snapshot. Reopen it before publishing anything else.
        return True
    return False


def notify(store, day, cutoff, now, reviewers, *, execution_enabled=False, auto_minutes=0):
    if day != str(now.astimezone(MADRID).date() + timedelta(days=1)):
        return "STALE_DISPATCH"
    report = store.read(f"recommendations/{day}.json")
    if report is None or report["date"] != day:
        return "NO_RECOMMENDATION"
    deadline = expiry(day, cutoff)
    result = report["recommendation"]
    phase3 = report.get("tou_simulation")
    targets = result.get("current_targets")
    target = result.get("recommended_soc")
    wants_review = (phase3["decision"] == "review" if phase3 is not None else result["decision"] == "recommend")
    actionable = wants_review and now < deadline
    edit_candidate = (phase3 is not None and phase3.get("decision") == "hold"
                      and phase3.get("decision_reason") == "NO_ROBUST_TOU_CHANGE")
    editable_only = edit_candidate and now < deadline
    if editable_only:
        strategies = phase3.get("strategies", {})
        current_periods = strategies.get("current", {}).get("periods")
        if (type(current_periods) is not list or len(current_periods) != 6
                or not isinstance(phase3.get("revision_inputs"), dict)
                or not isinstance(phase3.get("snapshot_sha256"), str)):
            raise ValueError("EDITABLE_TOU_BASELINE_UNAVAILABLE")
    if phase3 is None and actionable and (type(target) is not int or not 0 <= target <= 100
                       or type(targets) is not list or len(targets) != 2
                       or any(type(item) is not int or not 0 <= item <= 100 for item in targets)
                       or targets == [target, target]):
        raise ValueError("INVALID_PROPOSED_TARGET")
    current_path = f"approvals/current/{day}.json"
    current = store.read(current_path) or {}
    report_hash = digest(report)
    executable = phase3 is not None and actionable and execution_enabled
    if current.get("report_sha256") == report_hash:
        previous = store.read(proposal_path(day, current["proposal_id"])) or {}
        previous_payload = previous.get("payload", {})
        if ("revision_sha256" in previous_payload
                or (bool(previous_payload.get("execution_enabled")) == executable
                    and bool(previous_payload.get("editable_only")) == editable_only
                    and (not editable_only
                         or bool(previous_payload.get("edit_execution_enabled")) == bool(execution_enabled)))):
            return "ALREADY_NOTIFIED"
    payload = {"schema_version": 1, "date": day, "report_sha256": report_hash,
               "expires_at": deadline.isoformat(), "current_targets": targets,
               "slots_madrid": ["00:00–05:00", "05:00–08:00"],
               "proposed_targets": [target, target] if actionable else None, "actionable": actionable}
    if phase3 is not None:
        strategies = phase3.get("strategies", {})
        payload = {"schema_version": 2, "date": day, "report_sha256": report_hash,
                   "expires_at": deadline.isoformat(), "actionable": actionable,
                   "execution_enabled": executable, "snapshot_sha256": phase3.get("snapshot_sha256"),
                   "current_periods": strategies.get("current", {}).get("periods"),
                   "proposed_periods": strategies.get("full", {}).get("periods")}
        if editable_only:
            payload.update(editable_only=True, edit_execution_enabled=bool(execution_enabled),
                           proposed_periods=current_periods)
        if executable:
            payload.update(execution_binding(store, payload, report))
            if auto_minutes:
                payload["auto_apply_minutes"] = auto_minutes
    payload["short_commands"] = True
    identity = digest(payload)
    if proposal_path(day, identity) in store.entries:
        return "PREVIOUS_PROPOSAL"
    issue = open_proposal_issue(store, day, identity, issue_text(payload, identity, report), reviewers)
    number = issue["number"]
    changes = {proposal_path(day, identity): {"payload": payload, "issue": number, "created_at": now.isoformat()},
               current_path: {"proposal_id": identity, "report_sha256": report_hash}}
    close = []
    previous = current.get("proposal_id")
    if previous and decision_path(day, previous) not in store.entries:
        previous_issue = store.read(proposal_path(day, previous))["issue"]
        changes[decision_path(day, previous)] = terminal(
            day, previous, "superseded", now, replacement=identity, issue=previous_issue)
        close.append(previous_issue)
    if not actionable and not editable_only:
        status = "expired" if wants_review or edit_candidate else "no_change"
        changes[decision_path(day, identity)] = terminal(day, identity, status, now, issue=number)
        close.append(number)
    store.publish(changes)
    for number in close:
        close_issue(store, number)
    return "NOTIFIED"


def revise(store, payload, identity, report, record, actor, comment, arguments, reviewers, clock):
    day = payload["date"]
    deadline = datetime.fromisoformat(payload["expires_at"])
    try:
        if payload["schema_version"] != 2:
            raise ValueError("REVISION_INPUTS_UNAVAILABLE")
        simulation = report["tou_simulation"]
        periods = edit_periods(payload["proposed_periods"], arguments)
        if periods == payload["current_periods"]:
            raise ValueError("UNSAFE_TOU_PLAN")
        snapshot_day = date.fromisoformat(day) - timedelta(days=1)
        snapshot = store.read(f"evening/{snapshot_day}.json") or {}
        latest = store.read("parameters/latest.json")
        if (tou_preflight(payload, snapshot) != "EXECUTION_DISABLED"
                or (latest is not None and digest(latest) != payload["snapshot_sha256"])):
            raise ValueError("TOU_BASELINE_CHANGED")
        metrics = simulate_revision(simulation.get("revision_inputs"), payload["current_periods"], periods)
        current, original = (simulation["strategies"][key] for key in ("current", "full"))
        night = simulation["night_soc"]

        def summarize(row, worst):
            return {key: row[key] for key in ("net_cost_eur", "night_end_soc", "peak_import_kwh")} | {
                "worst_night_soc": worst}

        parent = report.get("revision")
        previous = parent["metrics"]["revised"] if parent else summarize(original, night["proposed_worst_soc"])
        revision = {
            "schema_version": 1, "date": day, "report_sha256": payload["report_sha256"],
            "original_proposal_id": parent["original_proposal_id"] if parent else identity,
            "parent_proposal_id": identity, "parent_issue": record["issue"],
            "actor_id": actor["id"], "actor_login": actor["login"],
            "comment_id": comment["id"], "commented_at": comment["created_at"],
            "previous_periods": payload["proposed_periods"], "periods": periods,
            "metrics": {"current": summarize(current, night["current_worst_soc"]),
                        "previous": previous, "revised": metrics},
        }
        if "first_tariff_periods" in simulation:
            revision["first_tariff_periods"] = simulation["first_tariff_periods"]
        revised_report = with_revision(report, revision)
        editable_only = payload.get("editable_only") is True
        revised = {**payload, "proposed_periods": periods, "revision_sha256": digest(revision),
                   "short_commands": True}
        if editable_only:
            revised.update(actionable=True, execution_enabled=payload.get("edit_execution_enabled") is True)
            revised.pop("editable_only", None)
            revised.pop("edit_execution_enabled", None)
        revised.pop("auto_apply_minutes", None)
        if revised["execution_enabled"]:
            binding = execution_binding(store, revised, revised_report)
            if (not editable_only
                    and any(binding[key] != payload[key]
                            for key in ("installation", "tou_baseline", "battery_baseline"))):
                raise ValueError("TOU_BASELINE_CHANGED")
            revised.update(binding)
    except ValueError as error:
        code = str(error)
        message = REASONS.get(code, "No se pudo validar el plan con los datos de referencia.")
        store.verify_private()
        store._request("POST", f"/issues/{record['issue']}/comments", {
            "body": f"Edición del comentario #{comment['id']} rechazada. {message} La propuesta sigue disponible."})
        return "EDIT_REJECTED"

    if clock() >= deadline:
        return "EDIT_EXPIRED"
    replacement = digest(revised)
    issue = open_proposal_issue(store, day, replacement, issue_text(revised, replacement, revised_report), reviewers)
    now = clock()
    if now >= deadline:
        close_issue(store, issue["number"])
        return "EDIT_EXPIRED"
    store.publish({
        revision_path(day, replacement): revision,
        proposal_path(day, replacement): {"payload": revised, "issue": issue["number"], "created_at": now.isoformat()},
        f"approvals/current/{day}.json": {"proposal_id": replacement, "report_sha256": payload["report_sha256"]},
        decision_path(day, identity): terminal(day, identity, "superseded", now, issue=record["issue"],
                                               replacement=replacement, replacement_issue=issue["number"],
                                               command="edit", comment_id=comment["id"], actor_id=actor["id"]),
    })
    close_replaced_issue(store, record["issue"], issue["number"])
    return "REVISED"


def decide(store, event, reviewers, now, *, clock=None):
    original = event["comment"]
    actor = event["sender"]
    parsed = parse_command(original["body"].strip())
    if (not parsed or event.get("action") != "created" or "pull_request" in event["issue"]
            or actor["id"] not in reviewers or actor["type"] != "User"
            or original["user"]["id"] != actor["id"]):
        return "IGNORED"
    command, day, identity, arguments = parsed
    if type(original.get("id")) is not int or original["id"] <= 0:
        return "INVALID_COMMENT_ID"
    resolved = resolve_proposal(store, event["issue"], day, identity)
    if resolved is None:
        return "UNKNOWN_PROPOSAL"
    day, identity = resolved
    record = store.read(proposal_path(day, identity))
    if record is None or record["issue"] != event["issue"]["number"]:
        return "UNKNOWN_PROPOSAL"
    payload = record["payload"]
    editable_only = payload.get("editable_only") is True
    if (digest(payload) != identity or payload["date"] != day
            or (not payload["actionable"] and not (editable_only and command == "edit"))
            or (editable_only and command != "edit")):
        return "INVALID_PROPOSAL"
    current = store.read(f"approvals/current/{day}.json") or {}
    if current.get("proposal_id") != identity:
        if command == "edit":
            decision = store.read(decision_path(day, identity)) or {}
            if (decision.get("command") in {"edit", "editar"} and decision.get("comment_id") == original["id"]
                    and decision.get("actor_id") == actor["id"]):
                close_replaced_issue(store, record["issue"], decision["replacement_issue"])
                return "ALREADY_REVISED"
        return "SUPERSEDED"
    path = decision_path(day, identity)
    if path in store.entries:
        return "ALREADY_DECIDED"
    comment = store._request("GET", f"/issues/comments/{original['id']}")
    if (comment["user"]["id"] != actor["id"] or comment["user"]["type"] != "User"
            or comment["body"] != original["body"]
            or comment["created_at"] != comment["updated_at"]
            or not comment["issue_url"].endswith(f"/issues/{record['issue']}")):
        return "COMMENT_CHANGED"
    created = datetime.fromisoformat(comment["created_at"])
    deadline = datetime.fromisoformat(payload["expires_at"])
    report = store.read(f"recommendations/{day}.json")
    if report is None or digest(report) != payload["report_sha256"]:
        return "REPORT_CHANGED"
    report = approval_report(store, payload, identity, report)
    if report is None:
        return "REVISION_CHANGED"
    issue = store._request("GET", f"/issues/{record['issue']}")
    if (issue["state"] != "open" or issue["title"] != f"Deye · {day} · {identity[:16]}"
            or not issue_body_matches(store, issue["body"], payload, identity, report)):
        return "ISSUE_CHANGED_OR_CLOSED"
    if created > now or created < datetime.fromisoformat(record["created_at"]).replace(microsecond=0):
        return "INVALID_EVENT_TIME"
    if command == "edit" and max(created, now) < deadline:
        return revise(store, payload, identity, report, record, actor, comment, arguments,
                      reviewers, clock or (lambda: now))
    status = "expired" if max(created, now) >= deadline else DECISIONS[command]
    if payload["schema_version"] == 2 and status == "approved":
        snapshot_day = date.fromisoformat(day) - timedelta(days=1)
        snapshot = store.read(f"evening/{snapshot_day}.json") or {}
        preflight = tou_preflight(payload, snapshot)
        latest_parameters = store.read("parameters/latest.json")
        if (preflight == "EXECUTION_DISABLED" and latest_parameters is not None
                and digest(latest_parameters) != payload["snapshot_sha256"]):
            preflight = "CONFIGURATION_CHANGED"
        status = {"EXECUTION_DISABLED": "approved" if payload.get("execution_enabled") is True else "simulation_approved",
                  "CONFIGURATION_CHANGED": "configuration_changed",
                  "CONFIGURATION_UNAVAILABLE": "configuration_unavailable"}[preflight]
    store.publish({path: terminal(day, identity, status, now, actor_id=actor["id"],
                                  actor_login=actor["login"], command=command, comment_id=original["id"],
                                  commented_at=created.isoformat(), issue=record["issue"])})
    close_issue(store, record["issue"])
    return status.upper()


def execute_event(factory, event, reviewers, clock, *, client_factory=DeyeControlClient):
    original = event["comment"]
    actor = event["sender"]
    parsed = parse_command(original["body"].strip())
    if (not parsed or parsed[0] != "approve" or event.get("action") != "created"
            or "pull_request" in event["issue"] or actor["type"] != "User"
            or actor["id"] not in reviewers or original["user"]["id"] != actor["id"]
            or type(original.get("id")) is not int or original["id"] <= 0):
        return "NO_EXECUTABLE_APPROVAL"
    _, day, identity, _ = parsed
    if identity is None:
        with closing(factory()) as store:
            resolved = resolve_proposal(store, event["issue"], day, identity)
        if resolved is None:
            return "NO_EXECUTABLE_APPROVAL"
        day, identity = resolved

    def authorize(store, now):
        record = store.read(proposal_path(day, identity)) or {}
        payload = record.get("payload") or {}
        decision = store.read(decision_path(day, identity)) or {}
        current = store.read(f"approvals/current/{day}.json") or {}
        if (payload.get("schema_version") != 2 or payload.get("execution_enabled") is not True
                or payload.get("actionable") is not True or payload.get("date") != day
                or digest(payload) != identity or current.get("proposal_id") != identity
                or current.get("report_sha256") != payload.get("report_sha256")
                or decision.get("status") != "approved" or decision.get("command") != "approve"
                or decision.get("date") != day or decision.get("proposal_id") != identity
                or decision.get("comment_id") != original["id"] or decision.get("actor_id") != actor["id"]
                or decision.get("issue") != event["issue"]["number"] or record.get("issue") != decision["issue"]):
            return None
        deadline = datetime.fromisoformat(payload["expires_at"])
        commented = datetime.fromisoformat(decision["commented_at"])
        recorded = datetime.fromisoformat(decision["recorded_at"])
        if not commented <= recorded <= now < deadline:
            return None
        comment = store._request("GET", f"/issues/comments/{original['id']}")
        if (comment["user"]["id"] != actor["id"] or comment["user"]["type"] != "User"
                or comment["body"] != original["body"] or comment["created_at"] != comment["updated_at"]
                or datetime.fromisoformat(comment["created_at"]) != commented
                or not comment["issue_url"].endswith(f"/issues/{record['issue']}")):
            return None
        report = store.read(f"recommendations/{day}.json")
        if not report or digest(report) != payload["report_sha256"]:
            return None
        report = approval_report(store, payload, identity, report)
        if report is None:
            return None
        binding = execution_binding(store, payload, report)
        if any(payload.get(key) != value for key, value in binding.items()):
            return None
        return payload

    return apply_approved(factory, client_factory, day, identity, authorize, clock)


def has_review_command(store, number, reviewers, day, identity, opened, now):
    for page in range(1, 101):
        comments = store._request("GET", f"/issues/{number}/comments?per_page=100&page={page}")
        for comment in comments:
            user = comment["user"]
            if user["type"] != "User" or user["id"] not in reviewers:
                continue
            parsed = parse_command(comment["body"].strip())
            if (parsed and (parsed[2] is None or parsed[1:3] == (day, identity))
                    and opened <= datetime.fromisoformat(comment["created_at"]) <= now):
                return True
        if len(comments) < 100:
            return False
    raise ValueError("ISSUE_COMMENT_LIMIT")


def execute_timeout(factory, reviewers, clock, *, client_factory=DeyeControlClient):
    day = str(clock().astimezone(MADRID).date() + timedelta(days=1))
    current_path = f"approvals/current/{day}.json"
    with closing(factory()) as store:
        identity = (store.read(current_path) or {}).get("proposal_id")
        if not identity:
            return "NO_EXECUTABLE_APPROVAL"
        path = decision_path(day, identity)
        decision = store.read(path)
        if decision:
            if decision["status"] == "auto_approved":
                issue = store._request("GET", f"/issues/{decision['issue']}")
                if issue["state"] == "open":
                    close_issue(store, decision["issue"])
            return "NO_EXECUTABLE_APPROVAL"

    def authorize(store, now):
        record = store.read(proposal_path(day, identity)) or {}
        payload = record.get("payload") or {}
        current = store.read(current_path) or {}
        minutes = payload.get("auto_apply_minutes")
        if (type(minutes) is not int or minutes <= 0 or payload.get("schema_version") != 2
                or payload.get("execution_enabled") is not True or payload.get("actionable") is not True
                or "revision_sha256" in payload or payload.get("date") != day or digest(payload) != identity
                or current.get("proposal_id") != identity
                or current.get("report_sha256") != payload.get("report_sha256") or path in store.entries
                or now >= datetime.fromisoformat(payload["expires_at"])):
            return None
        number = record["issue"]
        issue = store._request("GET", f"/issues/{number}")
        opened = datetime.fromisoformat(issue["created_at"])
        if (issue["state"] != "open" or "pull_request" in issue
                or issue["title"] != f"Deye · {day} · {identity[:16]}"
                or issue["user"]["login"] != "github-actions[bot]" or issue["user"]["type"] != "Bot"
                or now < opened + timedelta(minutes=minutes)):
            return None
        report = store.read(f"recommendations/{day}.json")
        if (report is None or digest(report) != payload["report_sha256"]
                or not issue_body_matches(store, issue["body"], payload, identity, report)):
            return None
        binding = execution_binding(store, payload, report)
        if any(payload.get(key) != value for key, value in binding.items()):
            return None
        if has_review_command(store, number, reviewers, day, identity, opened, now):
            return None
        return payload

    def auto_decision(store, now):
        number = store.read(proposal_path(day, identity))["issue"]
        return {path: terminal(day, identity, "auto_approved", now, issue=number, trigger="timeout")}

    result = apply_approved(factory, client_factory, day, identity, authorize, clock,
                            sending_changes=auto_decision)
    with closing(factory()) as store:
        decision = store.read(path)
        if decision and decision["status"] == "auto_approved":
            close_issue(store, decision["issue"])
    return result


def main():
    try:
        repository = os.environ["GITHUB_REPOSITORY"]
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        event_name = os.environ["GITHUB_EVENT_NAME"]
        if (event["repository"]["full_name"] != repository or event["repository"]["private"] is not True
                or os.environ["GITHUB_REF"] != "refs/heads/main"):
            raise ValueError("INVALID_EVENT_REPOSITORY")
        if event_name not in {"repository_dispatch", "issue_comment"}:
            raise ValueError("INVALID_EVENT")
        ids = reviewer_ids(os.environ["DEYE_APPROVER_IDS"])
        accounts = json.loads(os.environ["DEYE_APPROVER_LOGINS"])
        reviewers = {int(key): login for key, login in accounts.items()}
        if ids != reviewers.keys() or any(not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login) for login in reviewers.values()):
            raise ValueError("INVALID_REVIEWER_LOGINS")
        now = datetime.now(UTC)
        action = event.get("action")
        if event_name == "repository_dispatch" and action not in {"deye-recommendation", "deye-auto-apply"}:
            raise ValueError("INVALID_DISPATCH")
        def store_from_event():
            return GitHubPrivateStore(repository, os.environ["GH_TOKEN"],
                                      public_repository=os.environ["DEYE_APPROVAL_CODE_REPOSITORY"])
        enabled = os.environ.get("DEYE_TOU_WRITE_ENABLED") == "true"
        if event_name == "repository_dispatch" and action == "deye-auto-apply":
            if (not enabled or os.environ.get("DEYE_APPROVAL_STAGE") != "execute"
                    or not auto_apply_minutes(os.environ.get("DEYE_AUTO_APPLY_MINUTES") or "60")):
                return 0
            result = execute_timeout(store_from_event, reviewers, lambda: datetime.now(UTC))
            print("Automatic execution:", result)
            return 0 if result in {"VERIFIED", "NO_EXECUTABLE_APPROVAL", "ALREADY_ATTEMPTED"} else 1
        if os.environ.get("DEYE_APPROVAL_STAGE") == "execute":
            if not enabled or event_name != "issue_comment":
                return 0
            result = execute_event(store_from_event, event, reviewers, lambda: datetime.now(UTC))
            print("Approval execution:", result)
            return 0 if result in {"VERIFIED", "NO_EXECUTABLE_APPROVAL", "ALREADY_ATTEMPTED"} else 1
        store = store_from_event()
        try:
            if event_name == "issue_comment":
                result = decide(store, event, reviewers, now, clock=lambda: datetime.now(UTC))
            else:
                if reconcile_expiry(store, now):
                    store.close()
                    store = store_from_event()
                day = event["client_payload"]["date"]
                minutes = auto_apply_minutes(os.environ.get("DEYE_AUTO_APPLY_MINUTES") or "60")
                job_id = os.environ.get("DEYE_AUTO_APPLY_CRON_JOB_ID")
                api_key = os.environ.get("DEYE_CRON_JOB_API_KEY")
                if enabled and minutes and bool(job_id) != bool(api_key):
                    raise ValueError("INCOMPLETE_AUTO_APPLY_CRON_CONFIGURATION")
                result = notify(store, day,
                                os.environ.get("DEYE_APPROVAL_CUTOFF") or "23:00", now, reviewers,
                                execution_enabled=enabled,
                                auto_minutes=minutes if job_id and api_key else 0)
                if enabled and minutes and job_id and result in {"NOTIFIED", "ALREADY_NOTIFIED"}:
                    with closing(store_from_event()) as refreshed:
                        schedule_auto_apply(refreshed, day, repository, job_id, api_key, datetime.now(UTC))
        finally:
            store.close()
    except Exception:
        print("Approval event failed. Private details suppressed.")
        return 1
    print("Approval event:", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
