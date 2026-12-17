from copy import deepcopy
from datetime import timedelta
import json
import unittest
from unittest.mock import MagicMock, Mock, patch

from test_approve_deye import DAY, NOW, REVIEWERS, Store, approval
from deye_client import DeyeClientError
from deye_write_lock import InverterBusy, InverterLock
from recommend_deye import settings


class TouWriteTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.close = Mock()
        self.store.publish.side_effect = lambda changes: self.store.entries.update(deepcopy(changes)) or True
        self.serial = "TEST-INVERTER"
        self.store.entries["config/installation.json"] = {
            "installation_start": "2026-01-01", "timezone": "Europe/Madrid",
            "device_sn": self.serial, "station_id": 12,
        }
        current = [
            {"time": start, "soc": 45 + i, "power": 8000, "enableGridCharge": i < 2}
            for i, start in enumerate(("0000", "0200", "0900", "1000", "1600", "2100"))
        ]
        proposed = [{**row, "soc": 65, "enableGridCharge": i % 2 == 0}
                    for i, row in enumerate(current)]
        proposed[-1]["time"] = "2200"
        self.baseline = {"touAction": "on", "timeUseSettingItems": [
            {**row, "enableGeneration": False, "voltage": 49} for row in current
        ]}
        self.battery = {"battShutDownCapacity": 10, "battLowCapacity": 20}
        parameters = {
            "deye_read_tou": {"status": "available", "data": self.baseline},
            "deye_read_battery_settings": {"status": "available", "data": self.battery},
        }
        self.store.entries["evening/2026-11-20.json"] = {"parameters": parameters}
        metrics = dict.fromkeys((
            "net_cost_eur", "grid_charge_kwh", "peak_import_kwh", "soc_at_18", "soc_at_22",
            "final_soc", "load_kwh", "pv_kwh", "avoided_net_cost_eur", "avoided_objective_eur",
            "saving_vs_night_eur", "avoided_peak_import_kwh",
        ), 0)
        metrics.update(hours=[dict.fromkeys(("soc_end", "load_kwh", "import_kwh", "pv_kwh", "price"), 0)])
        report = self.store.entries[f"recommendations/{DAY}.json"]
        report["tou_simulation"] = {
            "decision": "review", "decision_reason": "SIMULATED_TOU_CHANGE", "confidence": "medium",
            "minimum_soc": 30, "snapshot_sha256": approval.digest(parameters),
            "strategies": {"current": {**metrics, "periods": current},
                           "night": {**metrics, "periods": current},
                           "full": {**metrics, "periods": proposed}},
            "current_soc": 55, "estimated_midnight_soc": 55, "horizon": {"hours": 1},
            "evening": {"load_kwh": 0, "pv_kwh": 0, "deficit_kwh": 0, "required_start_soc": 30},
            "changes": [],
        }
        self.body = {"deviceSn": self.serial, "timeUseSettingItems": [
            {**row, "time": f"{row['time'][:2]}:{row['time'][2:]}",
             "enableGeneration": False, "voltage": 49} for row in proposed
        ]}
        self.before, self.after = [
            {"touAction": "on", "timeUseSettingItems": [{**row, "enableSell": False} for row in rows]}
            for rows in (self.baseline["timeUseSettingItems"], self.body["timeUseSettingItems"])
        ]
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.start_dynamic_read.side_effect = [101, 102]
        self.client.read_dynamic_tou_result.side_effect = [self.before, self.after]
        self.client.read_order.return_value = (666, {})
        self.client.write_tou.return_value = {"orderId": 200}
        devices = {
            "deye_list_station_devices": {"deviceListItems": [
                {"deviceSn": self.serial, "deviceType": "INVERTER", "connectStatus": 1},
            ]},
            "deye_device_latest": {"deviceDataList": [
                {"deviceSn": self.serial, "collectionTime": int(NOW.timestamp()),
                 "dataList": [{"key": "SOC", "value": "55", "unit": "%"}]},
            ]},
            "deye_read_battery_settings": self.battery,
        }
        self.client.query_read.side_effect = lambda name, arguments: devices[name]
        self.client_factory = Mock(return_value=self.client)

    def vote(self, *, enabled=True, command="approve"):
        approval.notify(self.store, DAY, "23:00", NOW, REVIEWERS, execution_enabled=enabled)
        identity, event = self.store.event(command)
        decision = approval.decide(self.store, event, REVIEWERS, NOW)
        return identity, event, decision

    def execute(self, event, now=NOW):
        with patch("builtins.print"):
            return approval.execute_event(lambda: self.store, event, REVIEWERS, lambda: now,
                                          client_factory=self.client_factory)

    def audit(self, identity):
        return self.store.read(f"approvals/executions/{DAY}/{identity}.json")

    def start_automatic_proposal(self, minutes=60):
        approval.notify(self.store, DAY, "23:00", NOW, REVIEWERS,
                        execution_enabled=True, auto_minutes=minutes)
        return self.store.read(f"approvals/current/{DAY}.json")["proposal_id"]

    def run_timeout(self, minutes):
        now = NOW + timedelta(minutes=minutes)
        devices = self.client.query_read.side_effect

        def fresh_read(name, arguments):
            result = deepcopy(devices(name, arguments))
            if name == "deye_device_latest":
                result["deviceDataList"][0]["collectionTime"] = int(now.timestamp())
            return result

        with patch("builtins.print"):
            self.client.query_read.side_effect = fresh_read
            try:
                return approval.execute_timeout(lambda: self.store, REVIEWERS, lambda: now,
                                                client_factory=self.client_factory)
            finally:
                self.client.query_read.side_effect = devices

    def test_timeout_writes_the_published_body_once_and_audits_the_decision(self):
        identity = self.start_automatic_proposal(75)
        self.assertIn("75 min", self.store.issues[1]["body"])
        self.assertEqual(self.run_timeout(74), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()
        self.assertEqual(self.run_timeout(75), "VERIFIED")
        self.assertEqual(self.run_timeout(85), "NO_EXECUTABLE_APPROVAL")
        self.client.write_tou.assert_called_once_with(self.body)
        decision = self.store.read(approval.decision_path(DAY, identity))
        self.assertEqual((decision["status"], decision["trigger"]), ("auto_approved", "timeout"))
        self.assertEqual(self.audit(identity)["status"], "verified")
        self.assertEqual(self.store.issues[1]["state"], "closed")

    def test_cron_job_schedules_only_the_first_whole_minute_after_the_wait(self):
        self.start_automatic_proposal(75)
        self.store.issues[1]["created_at"] = (NOW + timedelta(seconds=20)).isoformat()
        repo = "test/DeyeCloud-data"
        with patch.object(approval.requests, "Session") as factory, patch("builtins.print"):
            session = factory.return_value.__enter__.return_value
            session.get.return_value = Mock(status_code=200, **{"json.return_value": {"jobDetails": {
                "url": f"https://api.github.com/repos/{repo}/dispatches", "requestMethod": 1,
                "extendedData": {"body": '{"event_type":"deye-auto-apply"}'},
            }}})
            session.patch.return_value.status_code = 200
            approval.schedule_auto_apply(self.store, DAY, repo, "42", "fake", NOW + timedelta(minutes=1))
            session.patch.assert_called_once()
            self.assertEqual(session.patch.call_args.args[0], "https://api.cron-job.org/jobs/42")
            self.assertEqual(session.patch.call_args.kwargs["json"], {"job": {"enabled": True, "schedule": {
                "timezone": "UTC", "expiresAt": 20261120191659, "hours": [19], "minutes": [16],
                "mdays": [20], "months": [11], "wdays": [-1],
            }}})
            session.reset_mock()
            approval.schedule_auto_apply(self.store, DAY, repo, "42", "fake", NOW + timedelta(minutes=76))
            session.patch.assert_not_called()

    def test_timeout_respects_a_reviewer_command_even_before_its_job_runs(self):
        identity = self.start_automatic_proposal()
        for command in ("approve", "reject", "cancel", "edit"):
            with self.subTest(command=command):
                self.store.event(command, short=True)
                self.assertEqual(self.run_timeout(60), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()
        self.assertIsNone(self.store.read(approval.decision_path(DAY, identity)))

    def test_timeout_skips_legacy_proposals(self):
        self.start_automatic_proposal(0)
        self.assertEqual(self.run_timeout(60), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()

    def test_timeout_rechecks_comments_after_the_inverter_preflight(self):
        identity = self.start_automatic_proposal()

        def dynamic_read(*args):
            self.store.event("cancel", short=True)
            return self.before

        self.client.read_dynamic_tou_result.side_effect = dynamic_read
        with self.assertRaisesRegex(ValueError, "APPROVAL_CHANGED"):
            self.run_timeout(60)
        self.client.write_tou.assert_not_called()
        self.assertIsNone(self.store.read(approval.decision_path(DAY, identity)))
        self.assertEqual(self.store.issues[1]["state"], "open")
        self.assertIsNone(self.audit(identity))
        reservation = next(value for path, value in self.store.entries.items()
                           if path.startswith("state/inverter-locks/"))
        self.assertFalse(reservation["locked"])

    def test_timeout_skips_expired_proposals(self):
        self.start_automatic_proposal()
        self.assertEqual(self.run_timeout(240), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()

    def start_editable_proposal(self, *, no_robust_change=False):
        report = self.store.read(f"recommendations/{DAY}.json")
        simulation = report["tou_simulation"]
        simulation["night_soc"] = {
            "minimum_soc": 30, "current_soc": 55, "proposed_soc": 55,
            "current_worst_soc": 55, "proposed_worst_soc": 55,
            "status": "met", "hour": 1, "next_band": "valley",
        }
        for row in simulation["strategies"].values():
            row["night_end_soc"] = 55
        simulation["revision_inputs"] = {
            "hours": [{"stamp": f"{DAY}T00:00:00+01:00", "hour": 0, "load": 0, "pv": 0,
                       "price": 0.1, "band": "valley"}],
            "stress_hours": [], "initial": 55, "limits": [30, 4, 4], "config": settings(),
            "night_hours": [0], "checkpoint": 1, "required_soc": 30,
        }
        if no_robust_change:
            simulation["decision"] = "hold"
            simulation["decision_reason"] = "NO_ROBUST_TOU_CHANGE"
            simulation["strategies"]["full"]["periods"] = deepcopy(
                simulation["strategies"]["current"]["periods"])
        approval.notify(self.store, DAY, "23:00", NOW, REVIEWERS, execution_enabled=True)
        return report

    def edit(self, arguments):
        identity, event = self.store.event("edit", short=True)
        for comment in (event["comment"], self.store.comment):
            comment["body"] += f" {arguments}"
        return identity, event

    def test_revision_replaces_issue_and_writes_exact_reviewed_body(self):
        report = self.start_editable_proposal()
        original = deepcopy(report)
        parent, event = self.edit("1:70:off")
        self.assertEqual(approval.decide(self.store, event, REVIEWERS, NOW), "REVISED")
        self.assertEqual(approval.decide(self.store, event, REVIEWERS, NOW), "ALREADY_REVISED")
        revised, vote = self.store.event(short=True)
        self.assertNotEqual(parent, revised)
        record = self.store.read(approval.proposal_path(DAY, revised))
        previous = self.store.read(approval.proposal_path(DAY, parent))
        self.assertEqual(record["payload"]["expires_at"], previous["payload"]["expires_at"])
        old_issue = self.store.issues[previous["issue"]]
        self.assertEqual(old_issue["state"], "closed")
        self.assertIn(f"#{record['issue']}", old_issue["body"])
        revision = self.store.read(approval.revision_path(DAY, revised))
        self.assertEqual(revision["original_proposal_id"], parent)
        self.assertAlmostEqual(revision["metrics"]["revised"]["night_end_soc"], 55)
        self.assertEqual(report, original)
        self.assertEqual(self.execute(event), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()
        self.assertEqual(approval.decide(self.store, vote, REVIEWERS, NOW), "APPROVED")
        expected = deepcopy(self.body)
        expected["timeUseSettingItems"][0].update(soc=70, enableGridCharge=False)
        body = self.store.issues[record["issue"]]["body"]
        self.assertIn("/deye edit 1:60:on 2:-:off", body)
        self.assertEqual(json.loads(body.split("~~~json\n")[1].split("\n~~~")[0]), expected)
        readback = {"touAction": "on", "timeUseSettingItems": [
            {**row, "enableSell": False} for row in expected["timeUseSettingItems"]]}
        self.client.read_dynamic_tou_result.side_effect = [self.before, readback]
        self.assertEqual(self.execute(vote), "VERIFIED")
        self.client.write_tou.assert_called_once_with(expected)

    def test_no_robust_change_keeps_edit_only_issue_open_then_requires_explicit_approval(self):
        self.start_editable_proposal(no_robust_change=True)
        original, _ = self.store.event("approve", short=True)
        original_record = self.store.read(approval.proposal_path(DAY, original))
        original_payload = original_record["payload"]
        original_issue = self.store.issues[original_record["issue"]]
        self.assertFalse(original_payload["actionable"])
        self.assertTrue(original_payload["editable_only"])
        self.assertFalse(original_payload["execution_enabled"])
        self.assertTrue(original_payload["edit_execution_enabled"])
        self.assertEqual(original_issue["state"], "open")
        self.assertIn("/deye edit 1:60:on", original_issue["body"])
        self.assertNotIn("/deye approve", original_issue["body"])
        self.assertNotIn(approval.decision_path(DAY, original), self.store.entries)

        _, approval_event = self.store.event("approve", short=True)
        self.assertEqual(approval.decide(self.store, approval_event, REVIEWERS, NOW), "INVALID_PROPOSAL")
        self.assertEqual(original_issue["state"], "open")

        parent, edit_event = self.edit("1:70:off")
        self.assertEqual(approval.decide(self.store, edit_event, REVIEWERS, NOW), "REVISED")
        revision_id = self.store.entries[f"approvals/current/{DAY}.json"]["proposal_id"]
        revision_record = self.store.read(approval.proposal_path(DAY, revision_id))
        revised_payload = revision_record["payload"]
        self.assertTrue(revised_payload["actionable"])
        self.assertFalse(revised_payload.get("editable_only", False))
        self.assertTrue(revised_payload["execution_enabled"])
        self.assertNotIn("auto_apply_minutes", revised_payload)
        self.assertEqual(self.store.issues[original_record["issue"]]["state"], "closed")
        self.assertEqual(self.store.issues[revision_record["issue"]]["state"], "open")

        _, vote = self.store.event("approve", short=True)
        self.assertEqual(approval.decide(self.store, vote, REVIEWERS, NOW), "APPROVED")
        self.assertEqual(self.store.issues[revision_record["issue"]]["state"], "closed")

    def test_no_robust_change_edit_only_issue_expires(self):
        self.start_editable_proposal(no_robust_change=True)
        identity, _ = self.store.event("edit", short=True)
        self.assertTrue(approval.reconcile_expiry(self.store, NOW + timedelta(hours=4)))
        self.assertEqual(self.store.read(approval.decision_path(DAY, identity))["status"], "expired")
        self.assertEqual(self.store.issues[1]["state"], "closed")

    def test_unsafe_edit_explains_reserve_failure_and_keeps_original(self):
        self.start_editable_proposal()
        parent, event = self.edit("1:20:-")
        with patch.object(self.store, "_request") as request:
            request.side_effect = lambda method, path, data=None: (
                {} if method == "POST" else self.store.request(method, path, data))
            self.assertEqual(approval.decide(self.store, event, REVIEWERS, NOW), "EDIT_REJECTED")
            method, path, data = request.call_args.args
            self.assertEqual((method, path), ("POST", "/issues/1/comments"))
            self.assertIn("reserva operativa", data["body"])
        self.assertNotIn(approval.decision_path(DAY, parent), self.store.entries)
        self.assertEqual(self.store.read(f"approvals/current/{DAY}.json")["proposal_id"], parent)
        self.assertEqual(self.store.issues[1]["state"], "open")

    def test_approval_writes_all_six_periods_and_holds_lock_until_verified(self):
        identity, event, decision = self.vote()
        self.assertEqual(decision, "APPROVED")
        self.assertEqual(self.store.read(approval.proposal_path(DAY, identity))["payload"]["write_body"],
                         self.body)

        def read_result(order):
            self.assertTrue(self.audit(identity)["locked"])
            with self.assertRaisesRegex(InverterBusy, "INVERTER_LOCKED"):
                with InverterLock(lambda: self.store, self.serial, lambda: NOW):
                    self.fail("another writer acquired the inverter")
            return {101: self.before, 102: self.after}[order]

        self.client.read_dynamic_tou_result.side_effect = read_result
        self.assertEqual(self.execute(event), "VERIFIED")
        self.client.write_tou.assert_called_once_with(self.body)
        self.assertEqual([call.args[0] for call in self.client.read_order.call_args_list],
                         [101, 200, 102])
        self.assertFalse(self.audit(identity)["locked"])
        self.assertEqual(self.audit(identity)["verification_order_id"], 102)
        self.assertEqual(self.execute(event), "ALREADY_ATTEMPTED")
        self.client.write_tou.assert_called_once()

    def test_simulation_approval_never_contacts_inverter(self):
        _, event, decision = self.vote(enabled=False)
        self.assertEqual(decision, "SIMULATION_APPROVED")
        self.assertEqual(self.execute(event), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()

    def test_issue_body_remains_stable_after_canonical_storage(self):
        approval.notify(self.store, DAY, "23:00", NOW, REVIEWERS, execution_enabled=True)
        identity, event = self.store.event()
        path = approval.proposal_path(DAY, identity)
        self.store.entries[path] = json.loads(approval.canonical(self.store.entries[path]))
        self.assertEqual(approval.decide(self.store, event, REVIEWERS, NOW), "APPROVED")

    def test_pending_issue_with_previous_json_order_can_be_approved(self):
        report_path = f"recommendations/{DAY}.json"
        self.store.entries[report_path] = json.loads(approval.canonical(self.store.entries[report_path]))
        approval.notify(self.store, DAY, "23:00", NOW, REVIEWERS, execution_enabled=True)
        identity, event = self.store.event()
        path = approval.proposal_path(DAY, identity)
        record = self.store.entries[path]
        report = self.store.entries[report_path]
        issue = self.store.issues[record["issue"]]
        legacy = approval.issue_text(record["payload"], identity, report, sort_write_keys=False)
        self.assertNotEqual(issue["body"], legacy)
        self.store.entries[path] = json.loads(approval.canonical(record))
        issue["body"] = legacy.replace('"soc": 65', '"soc": 64', 1)
        self.assertEqual(approval.decide(self.store, event, REVIEWERS, NOW), "ISSUE_CHANGED_OR_CLOSED")
        issue["body"] = legacy
        self.assertEqual(approval.decide(self.store, event, REVIEWERS, NOW), "APPROVED")

    def test_rejected_approval_never_contacts_inverter(self):
        _, event, decision = self.vote(command="reject")
        self.assertEqual(decision, "REJECTED")
        self.assertEqual(self.execute(event), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()

    def test_expired_or_edited_approval_never_contacts_inverter(self):
        _, event, _ = self.vote()
        self.assertEqual(self.execute(event, NOW + timedelta(hours=5)), "NO_EXECUTABLE_APPROVAL")
        self.store.comment["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
        self.assertEqual(self.execute(event), "NO_EXECUTABLE_APPROVAL")
        self.client_factory.assert_not_called()

    def test_different_inverters_can_be_reserved_independently(self):
        with InverterLock(lambda: self.store, self.serial, lambda: NOW):
            with InverterLock(lambda: self.store, "ANOTHER-INVERTER", lambda: NOW):
                pass

    def test_changed_tou_settings_allow_the_approved_schedule_to_be_applied(self):
        identity, event, _ = self.vote()
        self.before["timeUseSettingItems"][5]["soc"] += 1
        self.assertEqual(self.execute(event), "VERIFIED")
        self.assertFalse(self.audit(identity)["locked"])
        self.client.write_tou.assert_called_once_with(self.body)

    def test_rejected_lock_commit_never_touches_inverter(self):
        _, event, _ = self.vote()
        self.store.publish.side_effect = None
        self.store.publish.return_value = False
        with self.assertRaisesRegex(RuntimeError, "INVERTER_LOCK_COMMIT_FAILED"):
            self.execute(event)
        self.client_factory.assert_not_called()

    def test_terminal_write_failure_releases_without_verifying(self):
        identity, event, _ = self.vote()
        self.client.read_order.side_effect = [(666, {}), (500, {"error": "530"})]
        self.assertEqual(self.execute(event), "ORDER_FAILED")
        self.assertFalse(self.audit(identity)["locked"])
        self.client.start_dynamic_read.assert_called_once()

    def test_write_timeout_retains_lock_without_retry(self):
        identity, event, _ = self.vote()
        self.client.write_tou.side_effect = DeyeClientError("Timeout")
        self.assertEqual(self.execute(event), "EXECUTION_UNCONFIRMED")
        self.assertTrue(self.audit(identity)["locked"])
        self.assertEqual(self.execute(event), "ALREADY_ATTEMPTED")
        self.client.write_tou.assert_called_once()

    def test_verification_mismatch_retains_lock_and_records_difference(self):
        identity, event, _ = self.vote()
        self.after["timeUseSettingItems"][5]["soc"] = 40
        self.assertEqual(self.execute(event), "TOU_VERIFICATION_MISMATCH")
        record = self.audit(identity)
        self.assertTrue(record["locked"])
        self.assertEqual(record["differences"]["Time 6.soc"], {"esperado": 65, "leído": 40})
