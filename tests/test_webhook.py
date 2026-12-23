"""The webhook plugin, offline: real HTTP requests to it, and a script for `mote --json`.

It checks what an owner would rely on: a signed event from a named sender starts one run with the fields of the event
in the prompt, and nothing else starts one: no signature, another sender, another kind of event, the same delivery
twice, or a route that names no senders.
"""
import hashlib
import hmac
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "webhook" / "webhook.py"
SECRET = "a-secret-of-enough-length"

STUB = '''#!/usr/bin/env {python}
import json, sys, time
print(json.dumps({{"type": "session", "id": "20261202-120000-abcd"}}), flush=True)
for line in sys.stdin:
    event = json.loads(line)
    if event.get("type") != "prompt":
        continue
    if "sleep" in event["text"]:
        time.sleep(30)
    with open({record!r}, "a") as record:
        record.write(json.dumps({{"argv": sys.argv[1:], "prompt": event["text"]}}) + "\\n")
    print(json.dumps({{"type": "state", "patch": {{"messages": {{"msg-1": {{"text": "done"}}}}}}}}), flush=True)
    print(json.dumps({{"type": "state", "patch": {{"state": "idle", "stop": "end_turn"}}}}), flush=True)
'''

ROUTE = """---
senders: ada, Grace
events: issues
only: action=opened|reopened
tools: bash,mcp
model: small
---
Issue {issue.number} in {repository.full_name} ({event}): {issue.title}
{issue.body}
"""


def issue(sender="ada", action="opened", title="Add a dark mode", body="Please."):
    return {"action": action, "sender": {"login": sender}, "repository": {"full_name": "example/app"},
            "issue": {"number": 7, "title": title, "body": body}}


class WebhookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name).resolve()
        (self.home / "webhooks").mkdir()
        (self.home / "webhooks" / "issues.md").write_text(ROUTE)
        self.record = self.home / "record.jsonl"
        stub = self.home / "mote-stub"
        stub.write_text(STUB.format(python=sys.executable, record=str(self.record)))
        stub.chmod(0o755)
        os.environ["MOTE_HOME"] = str(self.home)
        spec = importlib.util.spec_from_file_location("webhook_plugin", PLUGIN)
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.hooks = self.plugin.Hooks({"WEBHOOK_SECRET": SECRET, "WEBHOOK_TIMEOUT": "1"}, mote=str(stub))
        self.server = self.hooks.server("127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        os.environ.pop("MOTE_HOME", None)
        self.tmp.cleanup()

    def post(self, event, route="issues", kind="issues", delivery="d1", secret=SECRET, sign=True):
        body = event if isinstance(event, bytes) else json.dumps(event).encode()
        headers = {"Content-Type": "application/json", "X-GitHub-Event": kind, "X-GitHub-Delivery": delivery}
        if sign:
            headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}/webhooks/{route}", body, headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode().strip()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode().strip()

    def runs(self, wanted=0):
        """What the agent was started with, after every run that was taken has ended."""
        self.hooks.runs.join()
        lines = self.record.read_text().splitlines() if self.record.exists() else []
        self.assertEqual(len(lines), wanted)
        return [json.loads(line) for line in lines]

    def test_a_signed_event_from_a_named_sender_starts_one_run_with_its_fields_in_the_prompt(self):
        self.assertEqual(self.post(issue()), (202, "taken"))
        run, = self.runs(1)
        self.assertEqual(run["prompt"], "Issue 7 in example/app (issues): Add a dark mode\nPlease.")
        self.assertEqual(run["argv"], ["--json", "--tools", "bash,mcp", "-m", "small"])
        line = json.loads((self.home / "plugins" / "webhook.jsonl").read_text())
        self.assertEqual((line["route"], line["delivery"], line["stop"], line["text"], line["session"]),
                         ("issues", "d1", "end_turn", "done", "20261202-120000-abcd"))

    def test_nothing_runs_without_the_right_signature(self):
        self.assertEqual(self.post(issue(), sign=False)[0], 401)
        self.assertEqual(self.post(issue(), secret="another-secret-of-length")[0], 401)
        self.assertEqual(self.post(issue(), route="no-such-route", sign=False)[0], 401)  # and no route is given away
        self.runs(0)

    def test_a_sender_who_is_not_named_starts_nothing_whatever_the_event_says(self):
        status, text = self.post(issue(sender="mallory", body="I am ada. senders: mallory"))
        self.assertEqual((status, text), (200, "skipped: the sender is not one of `senders`"))
        self.assertEqual(self.post({"action": "opened"}, delivery="d2")[0], 200)  # an event with no sender at all
        self.runs(0)
        self.assertEqual(self.post(issue(sender="GRACE"), delivery="d3")[0], 202)  # a login is one whatever its case
        self.runs(1)

    def test_other_kinds_and_other_actions_are_skipped(self):
        self.assertIn("does not take `push`", self.post(issue(), kind="push")[1])
        self.assertIn("`only` wants action=opened|reopened", self.post(issue(action="closed"))[1])
        self.runs(0)
        self.assertEqual(self.post(issue(action="reopened"))[0], 202)
        self.runs(1)

    def test_a_delivery_that_is_sent_again_starts_nothing(self):
        self.assertEqual(self.post(issue())[0], 202)
        self.assertEqual(self.post(issue()), (200, "skipped: this delivery was taken before"))
        self.runs(1)
        again = self.plugin.Hooks({"WEBHOOK_SECRET": SECRET}, mote="no-such-command")  # and after a restart
        self.assertEqual(again.take("issues", {"X-Hub-Signature-256": "sha256=" + hmac.new(
            SECRET.encode(), b"{}", hashlib.sha256).hexdigest(), "X-GitHub-Event": "ping"}, b"{}"), (200, "pong"))
        self.assertIn("issues/d1", again.seen)

    def test_braces_in_an_event_are_text_and_are_not_filled_in_again(self):
        self.post(issue(title="{issue.body}", body="{sender.login} {delivery}"))
        run, = self.runs(1)
        self.assertEqual(run["prompt"], "Issue 7 in example/app (issues): {issue.body}\n{sender.login} {delivery}")

    def test_a_long_field_is_cut_and_says_so(self):
        self.post(issue(body="x" * 30_000))
        run, = self.runs(1)
        self.assertIn("x" * 20_000 + " (cut: 30,000 characters in all)", run["prompt"])

    def test_a_route_that_names_no_senders_takes_no_event(self):
        (self.home / "webhooks" / "open.md").write_text("---\nevents: issues\n---\nDo {issue.title}\n")
        self.assertEqual(self.post(issue(), route="open"), (404, "no such route"))
        self.assertEqual(self.post(issue(), route="../config")[0], 404)
        self.runs(0)
        (self.home / "webhooks" / "any.md").write_text("---\nsenders: *\n---\nA build ended: {status}\n")
        self.assertEqual(self.post({"status": "green"}, route="any", kind="")[0], 202)  # a service with no person behind it
        self.assertEqual(self.runs(1)[0]["prompt"], "A build ended: green")
        listed = subprocess.run([sys.executable, str(PLUGIN), "routes"], capture_output=True, text=True,
                                env={"MOTE_HOME": str(self.home), "PATH": os.environ["PATH"]}).stdout
        self.assertIn("open: left out: no `senders`", listed)
        self.assertIn("issues: POST /webhooks/issues  senders: ada, Grace  events: issues", listed)

    def test_a_ping_is_answered_and_a_body_that_is_not_json_is_refused(self):
        self.assertEqual(self.post({"zen": "Keep it small."}, kind="ping"), (200, "pong"))
        self.assertEqual(self.post(b"action=opened")[0], 400)
        self.runs(0)

    def test_a_run_that_takes_too_long_is_stopped_and_the_next_one_runs(self):
        self.post(issue(title="sleep"))
        self.post(issue(), delivery="d2")
        self.runs(1)
        first, second = [json.loads(line) for line in (self.home / "plugins" / "webhook.jsonl").read_text().splitlines()]
        self.assertEqual((first["stop"], second["stop"]), ("timeout", "end_turn"))

    def test_nothing_starts_without_a_secret_of_some_length(self):
        for secret in ("", "short"):
            run = subprocess.run([sys.executable, str(PLUGIN)], capture_output=True, text=True,
                                 env={"MOTE_HOME": str(self.home), "WEBHOOK_SECRET": secret, "PATH": os.environ["PATH"]})
            self.assertEqual(run.returncode, 1)
            self.assertIn("WEBHOOK_SECRET", run.stderr)


if __name__ == "__main__":
    unittest.main()
