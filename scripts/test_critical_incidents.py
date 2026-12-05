import copy
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
import critical_incidents as c

NOW = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)
REPO = "owner/repo"
IDENT = "a"*24

def incident(**updates):
    return dict(schema=c.SCHEMA, repository=REPO, incident_id=IDENT, state="OPEN",
                reason="WORKFLOW_UNRECOVERED", component="forward", observed_at_utc=NOW.isoformat(),
                evidence_url="https://github.com/owner/repo/actions/runs/123", repair_attempts=2, **updates)

class Incidents(unittest.TestCase):
    def setUp(self):
        self.data = {}
        self.sent = []
    def read(self, repo, branch, path):
        return copy.deepcopy(self.data.get(path))
    def write(self, repo, path, value):
        self.data[path] = copy.deepcopy(value)
    def send(self, value, token, chat):
        self.assertEqual(self.data[c.RECEIPTS+IDENT+".json"]["delivery"], "SENDING")
        self.sent.append(value)
        return "SENT", 77
    def record(self, value, **kw):
        return c.record(value, REPO, NOW, read=self.read, write=self.write,
                        send=kw.pop("send", self.send), token=kw.pop("token", "123:a"),
                        chat_id="123", mode=kw.pop("mode","telegram"), **kw)
    def test_confirmed_telegram_receipt_and_dedupe(self):
        self.assertEqual(self.record(incident())["delivery"], "SENT")
        self.assertEqual(self.record(incident())["message_id"], 77)
        self.assertEqual(len(self.sent),1)
    def test_missing_secret_fallback(self):
        result = self.record(incident(), token="")
        self.assertTrue(result["chatgpt_fallback"])
        self.assertEqual(result["delivery"],"REPOSITORY_ONLY")
        self.assertEqual(self.sent,[])
    def test_repo_only_does_not_send_even_with_secrets(self):
        self.assertTrue(self.record(incident(), mode="repository_only")["chatgpt_fallback"])
        self.assertFalse(self.sent)
    def test_ambiguous_delivery_never_resends(self):
        self.assertEqual(self.record(incident(),send=lambda *a:("UNKNOWN",None))["delivery"],"UNKNOWN")
        self.assertTrue(self.record(incident())["chatgpt_fallback"])
        self.assertFalse(self.sent)
    def test_interrupted_send_does_not_duplicate(self):
        with self.assertRaises(RuntimeError):
            self.record(incident(),send=lambda *a: (_ for _ in ()).throw(RuntimeError()))
        self.assertEqual(self.record(incident())["delivery"],"SENDING")
        self.assertFalse(self.sent)
    def test_resolved_never_notifies_or_reopens(self):
        self.record(incident())
        value = dict(incident(),state="RESOLVED")
        self.assertFalse(self.record(value)["chatgpt_fallback"])
        with self.assertRaises(ValueError): self.record(incident())
        self.assertEqual(len(self.sent),1)
    def test_invalid_or_cross_repo_evidence_rejected(self):
        for value in (dict(incident(),evidence_url="https://evil.com"),
                      dict(incident(),component="x\nsecret"),
                      dict(incident(),repair_attempts=0),
                      dict(incident(),reason="WATCH_ONLY"),
                      dict(incident(),repository="other/repo")):
            with self.assertRaises(ValueError): self.record(value)
        self.assertFalse(self.data)
    def test_open_identity_immutable(self):
        self.record(incident())
        with self.assertRaises(ValueError):
            self.record(dict(incident(),component="other"))
    def test_guardian_consecutive_distinct_failures_and_resolution(self):
        state,i = c.guardian_transition({},REPO,"11",False,NOW)
        self.assertIsNone(i)
        state,i = c.guardian_transition(state,REPO,"11",False,NOW)
        self.assertIsNone(i)
        state,i = c.guardian_transition(state,REPO,"12",False,NOW)
        self.assertEqual(i["reason"],"GUARDIAN_FAILED")
        old_id = i["incident_id"]
        state,i = c.guardian_transition(state,REPO,"13",False,NOW)
        self.assertEqual(i["incident_id"],old_id)
        state,i = c.guardian_transition(state,REPO,"14",True,NOW)
        self.assertEqual(i["state"],"RESOLVED")
        self.assertEqual(state["failures"],0)
    def test_guardian_ignores_out_of_order_reruns(self):
        transition = c.guardian_transition
        state, _ = transition({}, REPO, "11", False, NOW, run_number=1)
        state, incident = transition(state, REPO, "12", False, NOW, run_number=2)
        self.assertIsNotNone(incident)
        self.assertEqual(transition(state, REPO, "11", True, NOW, run_number=1), (state, None))
        latest, _ = transition(state, REPO, "13", True, NOW, run_number=3)
        self.assertEqual(transition(latest, REPO, "12", False, NOW, run_number=2), (latest, None))
        self.assertEqual(latest["failures"], 0)

    def test_guardian_accepts_state_without_run_number(self):
        transition = c.guardian_transition
        state, _ = transition({}, REPO, "11", False, NOW)
        latest, incident = transition(state, REPO, "12", False, NOW, run_number=2)
        self.assertEqual(latest["last_run_number"], 2)
        self.assertEqual(incident["reason"], "GUARDIAN_FAILED")

    def test_inbox_only_data_paths(self):
        event = {"ref":"refs/heads/ops-critical","commits":[{"added":[c.PREFIX+IDENT+".json","scripts/x.py"]}]}
        self.assertEqual(c.inbox_paths(event, REPO),[c.PREFIX+IDENT+".json"])
        with self.assertRaises(ValueError): c.inbox_paths(dict(event,ref="refs/heads/main"), REPO)

    def test_inbox_resolves_omitted_push_file_lists(self):
        sha = "b" * 40
        path = c.PREFIX + IDENT + ".json"
        event = {"ref": "refs/heads/ops-critical", "commits": [{"id": sha}]}
        files = [{"filename": path, "status": "modified"},
                 {"filename": c.PREFIX + "c" * 24 + ".json", "status": "removed"},
                 {"filename": "other.json", "status": "added"}]
        with patch.object(c.guardian, "paged", return_value=files) as paged:
            self.assertEqual(c.inbox_paths(event, REPO), [path])
        paged.assert_called_once_with(f"repos/{REPO}/commits/{sha}", "files")

    def test_inbox_rejects_invalid_commit_without_querying_api(self):
        event = {"ref": "refs/heads/ops-critical", "commits": [{"id": "../main"}]}
        with patch.object(c.guardian, "paged") as paged:
            with self.assertRaisesRegex(ValueError, "invalid inbox commit"):
                c.inbox_paths(event, REPO)
        paged.assert_not_called()
    def test_telegram_failure_sanitized(self):
        with patch.object(c,"urlopen",side_effect=TimeoutError("secret token")):
            self.assertEqual(c.telegram(incident(),"123:x","123"),("UNKNOWN",None))

if __name__ == "__main__":
    unittest.main()
