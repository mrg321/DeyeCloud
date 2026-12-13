from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import approve_deye as approval
import recommend_deye as recommendation
import sync_deye_private as private_sync
from deye_private_store import ApprovalWorkflowMissing, GitHubPrivateStore


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 20, 18, tzinfo=timezone.utc)
DAY = "2026-11-21"
REVIEWERS = {123: "reviewer"}


class Store:
    def __init__(self):
        self.entries = {f"recommendations/{DAY}.json": {
            "date": DAY, "forecast": {"sunshine_hours": 3, "pv_kwh": 9},
            "recommendation": {"decision": "recommend", "confidence": "medium",
                               "current_targets": [40, 50], "recommended_soc": 60}}}
        self.issues = {}
        self.comment = None
        self.verify_private = Mock()
        self.publish = Mock(side_effect=self.entries.update)
        self._request = Mock(side_effect=self.request)

    def read(self, path):
        return self.entries.get(path)

    def request(self, method, path, data=None):
        if path.startswith("/issues?"):
            return list(self.issues.values())
        if path == "/users/reviewer":
            return {"login": "reviewer", "id": 123, "type": "User"}
        if (method, path) == ("POST", "/issues"):
            number = len(self.issues) + 1
            issue = {**data, "number": number, "state": "open",
                     "created_at": NOW.isoformat(),
                     "user": {"login": "github-actions[bot]", "type": "Bot"}, "assignees": [{"id": 123}]}
            self.issues[number] = issue
            return issue
        if path == "/issues/comments/42":
            return self.comment
        if "/comments?" in path:
            return [self.comment] if self.comment else []
        issue = self.issues[int(path.rsplit("/", 1)[1])]
        if method == "PATCH":
            issue.update(data)
        return issue

    def event(self, command="approve", actor_id=123, *, short=False):
        identity = self.entries[f"approvals/current/{DAY}.json"]["proposal_id"]
        number = self.entries[approval.proposal_path(DAY, identity)]["issue"]
        actor = {"id": actor_id, "login": "reviewer", "type": "User"}
        body = f"/deye {command}" if short else f"/deye {command} {DAY} {identity}"
        self.comment = {"id": 42, "user": actor, "body": body,
                        "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
                        "issue_url": f"https://api.github.com/repos/test/DeyeCloud-data/issues/{number}"}
        return identity, {"action": "created", "sender": actor,
                          "issue": {"number": number, "title": self.issues[number]["title"]},
                          "comment": self.comment.copy()}


class ApprovalTests(unittest.TestCase):
    def test_short_decisions_are_bound_to_the_registered_issue(self):
        for command, status in (("approve", "APPROVED"), ("reject", "REJECTED"), ("cancel", "CANCELLED")):
            with self.subTest(command=command):
                store = Store()
                approval.notify(store, DAY, "23:00", NOW, REVIEWERS)
                _, event = store.event(command, short=True)
                self.assertIn(f"\n/deye {command}\n", store.issues[1]["body"])
                wrong_issue = {**event, "issue": {**event["issue"], "number": 2}}
                self.assertEqual(approval.decide(store, wrong_issue, REVIEWERS, NOW), "UNKNOWN_PROPOSAL")
                self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), status)

    def test_approval_proposal_for_30_contains_only_the_two_night_targets(self):
        store = Store()
        result = store.entries[f"recommendations/{DAY}.json"]["recommendation"]
        result.update(recommended_soc=30, current_targets=[100, 100], reserve_soc=30,
                      minimum_allowed_soc=30, lower_targets_verified=True)
        self.assertEqual(approval.notify(store, DAY, "23:00", NOW, REVIEWERS), "NOTIFIED")
        identity, event = store.event()
        payload = store.entries[approval.proposal_path(DAY, identity)]["payload"]
        self.assertEqual(payload["proposed_targets"], [30, 30])
        self.assertEqual(payload["slots_madrid"], ["00:00–05:00", "05:00–08:00"])
        self.assertNotIn(approval.decision_path(DAY, identity), store.entries)
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "APPROVED")

    def test_dispatch_requires_private_workflow_file(self):
        store = object.__new__(GitHubPrivateStore)
        store.verify_private = Mock()
        store._request = Mock()
        store.entries = {}
        with self.assertRaises(ApprovalWorkflowMissing):
            store.dispatch_approval(DAY)
        store._request.assert_not_called()
        name = ".github/workflows/deye-approval.yml"
        store.entries[name] = {"type": "blob", "mode": "120000"}
        with self.assertRaises(ApprovalWorkflowMissing):
            store.dispatch_approval(DAY)
        store.entries[name]["mode"] = "100644"
        store.dispatch_approval(DAY)
        store.verify_private.assert_called_once()
        store._request.assert_called_once_with("POST", "/dispatches", {
            "event_type": "deye-recommendation", "client_payload": {"date": DAY}})

    def test_dispatch_uses_only_data_token_after_sync(self):
        with patch.object(recommendation, "GitHubPrivateStore") as store:
            recommendation.dispatch_approval("test/DeyeCloud-data", "data", "test/DeyeCloud", DAY)
        store.assert_called_once_with("test/DeyeCloud-data", "data", public_repository="test/DeyeCloud")
        store.return_value.dispatch_approval.assert_called_once_with(DAY)
        store.return_value.close.assert_called_once()

    def test_sync_replaces_all_managed_settings_before_enabling_writes(self):
        env = {name: f"fake-{name}" for name in private_sync.SECRET_NAMES}
        env.update(DEYE_APPROVAL_ENABLED="true", DEYE_TOU_WRITE_ENABLED="true",
                   DEYE_APPROVER_IDS="[123]", DEYE_APPROVER_LOGINS='{"123":"reviewer"}')
        with (patch.object(private_sync, "GitHubPrivateStore") as factory,
              patch.object(private_sync.subprocess, "run", return_value=Mock(returncode=0)) as run):
            private_sync.sync("test/DeyeCloud-data", "test/DeyeCloud", "installer", env)
        self.assertEqual(run.call_count, 4)
        for name, call in zip(private_sync.SECRET_NAMES, run.call_args_list):
            self.assertEqual(call.args[0], ["gh", "secret", "set", name, "--repo", "test/DeyeCloud-data"])
            self.assertEqual(call.kwargs["input"], env[name].encode("utf-8"))
            self.assertEqual(call.kwargs["env"]["GH_TOKEN"], "installer")
        store = factory.return_value
        self.assertEqual(store.verify_private.call_count, 4)
        store.sync_approval_workflow.assert_called_once()
        calls = store.sync_approval_variables.call_args_list
        self.assertEqual(calls[1].args[0]["DEYE_APPROVAL_CUTOFF"], "23:00")
        self.assertEqual(calls[1].args[0]["DEYE_AUTO_APPLY_CRON_JOB_ID"], "0")
        self.assertEqual(calls[-1].args[0], {"DEYE_TOU_WRITE_ENABLED": "true", "DEYE_APPROVAL_ENABLED": "true"})

    def test_sync_copies_cron_job_id_and_api_key_from_source(self):
        env = {name: "fake-value" for name in private_sync.SECRET_NAMES}
        env.update(DEYE_AUTO_APPLY_CRON_JOB_ID="42", DEYE_CRON_JOB_API_KEY="fake-cron-key")
        with (patch.object(private_sync, "GitHubPrivateStore") as factory,
              patch.object(private_sync.subprocess, "run", return_value=Mock(returncode=0)) as run):
            private_sync.sync("test/DeyeCloud-data", "test/DeyeCloud", "installer", env)
        self.assertEqual(run.call_args.args[0],
                         ["gh", "secret", "set", "DEYE_CRON_JOB_API_KEY", "--repo", "test/DeyeCloud-data"])
        self.assertEqual(run.call_args.kwargs["input"], b"fake-cron-key")
        variables = factory.return_value.sync_approval_variables.call_args_list[1].args[0]
        self.assertEqual(variables["DEYE_AUTO_APPLY_CRON_JOB_ID"], "42")
        self.assertNotIn("DEYE_CRON_JOB_API_KEY", variables)

    def test_sync_failure_stops_before_installing_or_enabling(self):
        env = {name: "fake-value" for name in private_sync.SECRET_NAMES}
        with (patch.object(private_sync, "GitHubPrivateStore") as factory,
              patch.object(private_sync.subprocess, "run", return_value=Mock(returncode=1))):
            with self.assertRaisesRegex(RuntimeError, "SECRET_SYNC_FAILED_DEYE_APP_ID"):
                private_sync.sync("test/DeyeCloud-data", "test/DeyeCloud", "installer", env)
        store = factory.return_value
        store.sync_approval_variables.assert_called_once_with({
            "DEYE_TOU_WRITE_ENABLED": "false", "DEYE_APPROVAL_ENABLED": "false"})
        store.sync_approval_workflow.assert_not_called()
        store.close.assert_called_once()

    def test_variable_sync_overwrites_and_creates_values(self):
        store = object.__new__(GitHubPrivateStore)
        store.verify_private = Mock()
        store._request = Mock(side_effect=[{"value": "[456]"}, {}, None, {}])
        store.sync_approval_variables({"DEYE_APPROVER_IDS": "[123]", "DEYE_APPROVAL_CUTOFF": "23:00"})
        self.assertEqual(store._request.call_args_list[1].args, ("PATCH", "/actions/variables/DEYE_APPROVER_IDS",
                         {"name": "DEYE_APPROVER_IDS", "value": "[123]"}))
        self.assertEqual(store._request.call_args.args, ("POST", "/actions/variables",
                         {"name": "DEYE_APPROVAL_CUTOFF", "value": "23:00"}))
        self.assertEqual(store.verify_private.call_count, 2)

    def test_workflow_sync_creates_and_overwrites_using_current_sha(self):
        store = object.__new__(GitHubPrivateStore)
        store.entries = {}
        store._request = Mock(return_value={"private": True, "visibility": "private", "default_branch": "main"})
        store.sync_approval_workflow(b"{}")
        method, path, body = store._request.call_args.args
        self.assertEqual((method, path), ("PUT", "/contents/.github/workflows/deye-approval.yml"))
        self.assertEqual(body["branch"], "main")
        self.assertNotIn("sha", body)
        store._request.reset_mock()
        store.entries[".github/workflows/deye-approval.yml"] = {
            "type": "blob", "mode": "100644", "sha": "a" * 40}
        store.sync_approval_workflow(b"{}")
        self.assertEqual(store._request.call_args.args[2]["sha"], "a" * 40)

    def notify(self, store):
        return approval.notify(store, DAY, "23:00", NOW, REVIEWERS)

    def test_workflow_entry_point_from_dispatch_through_mobile_comment(self):
        store = Store()
        store.close = Mock()
        repository = {"full_name": "test/DeyeCloud-data", "private": True}
        with TemporaryDirectory() as directory:
            event_file = Path(directory) / "event.json"
            env = {"GITHUB_REPOSITORY": repository["full_name"], "GITHUB_REF": "refs/heads/main",
                   "GITHUB_EVENT_PATH": str(event_file), "GITHUB_EVENT_NAME": "repository_dispatch",
                   "GH_TOKEN": "fixture", "DEYE_APPROVAL_CODE_REPOSITORY": "test/DeyeCloud",
                   "DEYE_APPROVER_IDS": "[123]", "DEYE_APPROVER_LOGINS": '{"123":"reviewer"}'}
            with patch.dict("os.environ", env, clear=True), patch.object(approval, "datetime", wraps=datetime) as clock, \
                    patch.object(approval, "GitHubPrivateStore", return_value=store), patch("builtins.print"):
                clock.now.return_value = NOW
                event_file.write_text(json.dumps({"repository": repository, "action": "deye-recommendation",
                                                  "client_payload": {"date": DAY}}), encoding="utf-8")
                self.assertEqual(approval.main(), 0)
                identity, comment = store.event()
                event_file.write_text(json.dumps({**comment, "repository": repository}), encoding="utf-8")
                with patch.dict("os.environ", {"GITHUB_EVENT_NAME": "issue_comment"}):
                    self.assertEqual(approval.main(), 0)
            self.assertEqual(store.entries[approval.decision_path(DAY, identity)]["status"], "approved")

    def test_decisions_are_audited_once_and_close_the_issue(self):
        for command, expected in approval.DECISIONS.items():
            with self.subTest(command=command):
                store = Store()
                self.assertEqual(self.notify(store), "NOTIFIED")
                self.assertEqual(self.notify(store), "ALREADY_NOTIFIED")
                identity, event = store.event(command)
                self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), expected.upper())
                path = approval.decision_path(DAY, identity)
                self.assertEqual(store.entries[path]["actor_id"], 123)
                self.assertEqual(store.entries[path]["status"], expected)
                self.assertEqual(store.issues[1]["state"], "closed")
                self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "ALREADY_DECIDED")
                self.assertEqual(store.publish.call_count, 2)

    def test_unauthorized_and_edited_comments_never_record_approval(self):
        store = Store()
        self.notify(store)
        identity, event = store.event(actor_id=456)
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "IGNORED")
        _, event = store.event()
        store.comment["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "COMMENT_CHANGED")
        _, event = store.event()
        store.issues[1]["body"] += "\nEdit"
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "ISSUE_CHANGED_OR_CLOSED")
        self.assertNotIn(approval.decision_path(DAY, identity), store.entries)

    def test_report_changes_and_new_proposal_invalidate_old_commands(self):
        store = Store()
        self.notify(store)
        identity, event = store.event()
        store.entries[f"recommendations/{DAY}.json"]["recommendation"]["recommended_soc"] = 70
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "REPORT_CHANGED")
        self.assertEqual(self.notify(store), "NOTIFIED")
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "SUPERSEDED")
        self.assertEqual(store.entries[approval.decision_path(DAY, identity)]["status"], "superseded")
        self.assertEqual(store.issues[1]["state"], "closed")

    def test_expiry_blocks_late_processing_and_reconciles_without_polling(self):
        for elapsed in (timedelta(hours=4), timedelta(days=1)):
            with self.subTest(elapsed=elapsed):
                store = Store()
                self.notify(store)
                identity, event = store.event()
                if elapsed.days:
                    store.entries["approvals/proposals"] = {"type": "tree"}
                    store.entries[f"approvals/proposals/{DAY}"] = {"type": "tree"}
                    self.assertTrue(approval.reconcile_expiry(store, NOW + elapsed))
                else:
                    self.assertEqual(approval.decide(store, event, REVIEWERS, NOW + elapsed), "EXPIRED")
                self.assertEqual(store.entries[approval.decision_path(DAY, identity)]["status"], "expired")
        self.assertEqual(approval.expiry("2026-03-30", "23:00").utcoffset(), timedelta(hours=2))
        with self.assertRaisesRegex(ValueError, "AMBIGUOUS"):
            approval.expiry("2026-10-26", "02:30")

    def test_retry_binds_existing_issue_after_interrupted_publication(self):
        store = Store()
        with patch.object(store, "publish", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.notify(store)
        self.assertEqual(len(store.issues), 1)
        self.assertEqual(self.notify(store), "NOTIFIED")
        self.assertEqual(len(store.issues), 1)

    def test_hold_creates_information_without_approval_commands(self):
        store = Store()
        store.entries[f"recommendations/{DAY}.json"]["recommendation"]["decision"] = "hold"
        self.notify(store)
        identity, event = store.event()
        self.assertNotIn("/deye approve", store.issues[1]["body"])
        self.assertEqual(approval.decide(store, event, REVIEWERS, NOW), "INVALID_PROPOSAL")
        self.assertEqual(store.entries[approval.decision_path(DAY, identity)]["status"], "no_change")

    def test_dry_run_cannot_dispatch_an_approval(self):
        with patch.dict("os.environ", {"DEYE_APPROVAL_ENABLED": "true", "DEYE_RECOMMENDATION_ENABLED": "true"},
                        clear=True), patch.object(recommendation, "GitHubPrivateStore") as store, \
                patch.object(recommendation, "run", return_value="DRY_RUN_COMPLETED"), patch("builtins.print"):
            self.assertEqual(recommendation.main(["--dry-run"]), 0)
        store.return_value.dispatch_approval.assert_not_called()

    def test_workflow_has_one_shot_dispatch_and_narrow_permissions(self):
        workflow = json.loads((ROOT / "config/deye-approval.workflow.example.json").read_text())
        self.assertEqual(workflow["on"], {
            "repository_dispatch": {"types": ["deye-recommendation", "deye-auto-apply"]},
            "issue_comment": {"types": ["created"]},
        })
        job = workflow["jobs"]["approval"]
        self.assertEqual(job["permissions"], {"contents": "write", "issues": "write"})
        self.assertLessEqual(job["timeout-minutes"], 15)
        self.assertIn("github.event.repository.private", job["if"])
        self.assertIn("DEYE_APPROVER_IDS", job["if"])
        checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"repository": "mrg321/DeyeCloud",
                                            "ref": "refs/heads/main", "persist-credentials": False})
        approval_step, write_step = job["steps"][-2:]
        self.assertNotIn("secrets.DEYE_APP", json.dumps(approval_step))
        self.assertEqual(approval_step["if"], "${{ github.event.action != 'deye-auto-apply' }}")
        self.assertIn("deye-auto-apply", write_step["if"])
        self.assertIn("DEYE_TOU_WRITE_ENABLED", write_step["if"])
        self.assertEqual(write_step["env"]["DEYE_APPROVAL_STAGE"], "execute")
        self.assertNotIn("sleep", json.dumps(workflow))


if __name__ == "__main__":
    unittest.main()
