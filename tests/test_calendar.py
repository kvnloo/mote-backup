"""The calendar, `mote serve` and a home with no git. Offline: no model calls."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from datetime import datetime
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path

os.environ["MOTE_HOME"] = tempfile.mkdtemp(prefix="mote-test-")
# One owner in every test file: `unittest discover` loads them all into one process, where the first home made is
# the home of all, and the tests of the prompt read the owner from it.
os.environ["MOTE_OWNER"] = "Ada Lovelace (Analytical Engines)"
# The tests start `python -m mote.cli`, which has to find this checkout also when mote is not installed.
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(__file__).resolve().parent.parent), os.environ.get("PYTHONPATH")]))

from mote import calendar, home, serve  # noqa: E402
from mote.calendar import following  # noqa: E402
from fake import FakeProvider, reply, text  # noqa: E402

home.init()
home.track()
KEY = "a-key-of-sixteen-chars"


def at(s):
    return datetime.fromisoformat(s)


class When(unittest.TestCase):
    def test_cron_fields(self):
        t = at("2026-11-24 10:07")  # a Tuesday
        self.assertEqual(following("*/15 * * * *", t), at("2026-11-24 10:15"))
        self.assertEqual(following("0 9 * * 1-5", t), at("2026-11-25 09:00"))
        self.assertEqual(following("0 9 * * 1-5", at("2026-11-27 09:00")), at("2026-11-30 09:00"))  # over the weekend
        self.assertEqual(following("30 8 1 * *", t), at("2026-12-01 08:30"))
        self.assertEqual(following("0 0 29 2 *", t), at("2028-02-29 00:00"))
        self.assertEqual(following("0 12 * * 7", t), following("0 12 * * 0", t))  # both are Sunday
        self.assertEqual(following("0 12 * * 0", t), at("2026-11-29 12:00"))
        self.assertEqual(following("0 0 1 * 5", t), at("2026-11-27 00:00"))  # the 1st or a Friday, as cron does
        self.assertEqual(following("5,35 9-10 * * *", t), at("2026-11-24 10:35"))
        self.assertIsNone(following("0 0 31 2 *", t))  # a day that never comes

    def test_interval_and_one_time(self):
        t = at("2026-11-24 10:07")
        self.assertEqual(following("every 15m", t), at("2026-11-24 10:22"))
        self.assertEqual(following("every 6 hours", t), at("2026-11-24 16:07"))
        self.assertEqual(following("2026-12-01 09:00", t), at("2026-12-01 09:00"))
        self.assertIsNone(following("2026-11-01 09:00", t))  # one time, and it has passed
        for bad in ("soon", "61 * * * *", "* * * *", "a b c d e"):
            with self.assertRaises(ValueError, msg=bad):
                following(bad, t)


class Events(unittest.TestCase):
    def setUp(self):
        for folder in (calendar.DIR, calendar.RAN):
            shutil.rmtree(folder, ignore_errors=True)
        calendar.DIR.mkdir()
        calendar.LOG.unlink(missing_ok=True)
        self.sent, self.fake = [], FakeProvider([])

    def event(self, name, head, prompt="", written="2026-11-24 10:00"):
        path = calendar.DIR / f"{name}.md"
        path.write_text(f"---\n{head}\n---\n{prompt}\n")
        os.utime(path, (at(written).timestamp(),) * 2)

    def run_due(self, now, script=()):
        self.fake.script, lines = list(script), []
        code = calendar.run_due(at(now), self.fake, lambda *a: self.sent.append(a), lines.append)
        self.assertEqual(self.fake.script, [])
        return code, lines

    def log(self):
        return [json.loads(line) for line in calendar.LOG.read_text().splitlines()]

    def test_a_command_with_no_prompt_never_calls_the_model(self):
        self.event("disk", "when: every 5m\nrun: echo 91% full\nto: http://team/v1/messages")
        self.assertEqual(self.run_due("2026-11-24 10:04"), (0, []))  # not due yet
        code, lines = self.run_due("2026-11-24 10:05")
        self.assertEqual((code, len(lines), self.fake.requests), (0, 1, []))
        self.assertEqual(self.sent, [("http://team/v1/messages", "disk", "91% full")])
        self.assertEqual(self.run_due("2026-11-24 10:06")[1], [])  # it ran: not due again
        self.assertEqual(len(self.run_due("2026-11-24 10:10")[1]), 1)
        self.assertEqual([(e["event"], e["ok"], e["said"]) for e in self.log()], [("disk", True, "91% full")] * 2)

    def test_no_capacity_leaves_the_first_event_due(self):
        self.event("early", "when: every 1m\nrun: echo ready\noverlap: wait")
        now = at("2026-11-24 10:01")
        self.assertEqual(calendar.run_due(now, admit=lambda: False), 0)
        self.assertFalse((calendar.RAN / "early").exists())
        self.assertFalse(calendar.LOG.exists())
        self.assertEqual(len(self.run_due("2026-11-24 10:01")[1]), 1)

    def test_capacity_is_checked_after_delivery_and_before_the_next_claim(self):
        self.event("a", "when: every 1m\nrun: echo done\nto: http://team\noverlap: wait")
        self.event("b", "when: every 1m\nrun: echo later")
        now = at("2026-11-24 10:01")

        def offline(*args):
            self.sent.append(args)
            raise OSError("offline")

        lines = []
        code = calendar.run_due(now, send=offline, out=lines.append, admit=lambda: not self.sent)
        self.assertEqual((code, len(lines)), (1, 1))
        self.assertEqual(self.sent, [("http://team", "a", "done")])
        self.assertIn("undelivered", self.log()[0])
        self.assertFalse((calendar.RAN / "b").exists())
        self.assertEqual(len(self.run_due("2026-11-24 10:01")[1]), 1)
        self.assertEqual([e["event"] for e in self.log()], ["a", "b"])

    def test_many_missed_times_are_one_run(self):
        self.event("tick", "when: * * * * *\nrun: echo hi")
        self.assertEqual(len(self.run_due("2026-11-24 18:00")[1]), 1)

    def test_the_prompt_gets_the_output_and_the_answer_is_sent(self):
        self.event("sales", "when: 0 9 * * *\nrun: echo 12 sales\nmodel: small", "Say if this is unusual.")
        cfg = json.loads((home.HOME / "config.json").read_text())
        (home.HOME / "config.json").write_text(json.dumps({**cfg, "to": "http://default/v1/chat/completions",
                                                           "models": {"small": {"model": "small-model"}}}))
        try:
            code, _ = self.run_due("2026-11-25 09:00", [reply(text("Normal for a Wednesday."))])
        finally:
            (home.HOME / "config.json").write_text(json.dumps(cfg))
        asked = self.fake.requests[0]["messages"][0]["content"]
        self.assertEqual(asked, "Say if this is unusual.\n\nOutput of `echo 12 sales`:\n12 sales")
        self.assertEqual(self.sent, [("http://default/v1/chat/completions", "sales", "Normal for a Wednesday.")])
        entry = self.log()[0]
        session = home.HOME / "sessions" / f"{entry['session']}.jsonl"
        self.assertEqual(json.loads(session.read_text().splitlines()[0])["model"], "small-model")

    def test_a_calendar_request_can_retry_after_partial_text(self):
        self.event("news", "when: every 1m\nto: http://team", "Any news?")
        request = self.fake.request

        def interrupted(system, messages, tools, cfg, on_text, retry_after_text=False):
            on_text("partial")
            if not retry_after_text:
                raise ConnectionResetError()
            return request(system, messages, tools, cfg, on_text)

        self.fake.request = interrupted
        code, _ = self.run_due("2026-11-24 10:01", [reply(text("complete"))])
        self.assertEqual((code, self.sent), (0, [("http://team", "news", "complete")]))
        self.assertEqual(self.log()[0]["said"], "complete")

    def test_no_output_and_silent_send_nothing(self):
        self.event("quiet", "when: every 1m\nrun: true\nto: http://team", "Never asked.")
        self.event("silent", "when: every 1m\nto: http://team", "Anything new?")
        code, lines = self.run_due("2026-11-24 10:01", [reply(text("[SILENT]"))])
        self.assertEqual((code, self.sent, len(self.fake.requests)), (0, [], 1))
        self.assertTrue(all("said nothing" in line for line in lines), lines)

    def test_the_log_keeps_the_exit_code_after_long_output(self):
        self.event("long", "when: every 1m\nrun: printf '%03000d' 0; exit 7\nto: http://team")
        code, _ = self.run_due("2026-11-24 10:01")
        line, = self.log()
        self.assertEqual((code, line["ok"], len(line["said"])), (1, False, 2000))
        self.assertTrue(line["said"].endswith("[exit 7]"))
        self.assertEqual(self.sent[0][2], "calendar/long failed: " + "0" * 3000 + "\n[exit 7]")

    def test_a_failure_goes_to_its_own_address(self):
        self.event("broken", "when: every 1m\nrun: echo no disk; false\nto: http://team\nfail: http://alerts", "Never asked.")
        code, lines = self.run_due("2026-11-24 10:01")
        self.assertEqual((code, self.fake.requests), (1, []))
        self.assertEqual(self.sent, [("http://alerts", "broken", "calendar/broken failed: no disk\n[exit 1]")])
        self.assertIn("failed", lines[0])

    def test_the_log_records_when_a_run_ends_even_if_delivery_fails(self):
        self.event("slow", "when: every 1m\nrun: echo ready\nto: http://team")

        def fail(*args):
            clock.now.return_value = at("2026-11-24 10:03:07")
            raise OSError("offline")

        with mock.patch.object(calendar, "datetime", wraps=datetime) as clock:
            clock.now.return_value = at("2026-11-24 10:01")
            self.assertEqual(calendar.run_due(at("2026-11-24 10:01"), send=fail, out=lambda line: None), 1)
        line, = self.log()
        self.assertIn("undelivered", line)
        self.assertEqual(line["ended"], "2026-11-24 10:03:07")
        del line["ended"]
        calendar.LOG.write_text(json.dumps(line) + "\n")
        self.assertIn(calendar.show(line), calendar.listing(at("2026-11-24 10:02")))

    def test_a_run_that_ends_on_a_refusal_or_on_max_tokens_has_failed(self):
        for name, stop in (("declined", "refusal"), ("cut", "max_tokens")):
            self.event(name, "when: every 1m\nto: http://team\nfail: http://alerts", "Anything new?")
            code, lines = self.run_due("2026-11-24 10:01", [reply(text("Half an ans"), stop=stop)])
            self.assertEqual((code, self.sent.pop()), (1, ("http://alerts", name, f"calendar/{name} failed: the run ended on {stop}")))
            entry = self.log()[-1]
            self.assertEqual((entry["ok"], entry["said"], bool(entry["session"])), (False, f"the run ended on {stop}", True))
            (calendar.DIR / f"{name}.md").unlink()

    def test_a_frequent_event_cannot_keep_a_later_name_waiting(self):
        self.event("a", "when: every 1m")
        self.event("z", "when: */15 * * * *")
        self.event("bad", "when: tomorrow")
        self.assertEqual(calendar.claim(at("2026-11-24 10:15"))[0], "a")
        self.assertEqual(calendar.claim(at("2026-11-24 10:16"))[0], "z")
        self.assertEqual(calendar.claim(at("2026-11-24 10:16"))[0], "a")
        self.assertIsNone(calendar.claim(at("2026-11-24 10:16")))

    def test_events_due_together_go_by_name(self):
        for name in ("z", "a"):
            self.event(name, "when: every 1m")
        now = at("2026-11-24 10:01")
        self.assertEqual([calendar.claim(now)[0] for _ in range(2)], ["a", "z"])

    def test_two_callers_never_start_one_event_twice(self):
        self.event("once", "when: every 1m\nrun: echo x")
        now = at("2026-11-24 10:01")
        self.assertEqual(calendar.claim(now)[0], "once")
        self.assertIsNone(calendar.claim(now))

    def test_wait_leaves_a_busy_event_due_and_runs_the_others(self):
        self.event("first", "when: every 1m\noverlap: wait\nrun: echo ready\nto: http://team")
        self.event("second", "when: every 2m\nrun: true")

        def deliver(*args):
            self.assertEqual(self.run_due("2026-11-24 10:04")[0], 0)
            self.assertEqual([row["event"] for row in self.log()], ["second"])
            self.assertEqual(calendar.last(calendar.DIR / "first.md"), at("2026-11-24 10:01"))

        calendar.run_due(at("2026-11-24 10:01"), self.fake, deliver, lambda line: None)
        self.assertNotIn("undelivered", self.log()[-1])
        self.assertEqual(self.run_due("2026-11-24 10:04")[0], 0)
        self.assertEqual([row["event"] for row in self.log()], ["second", "first", "first"])

    def test_overlap_is_allowed_by_default(self):
        self.event("poll", "when: every 1m\nrun: true")
        for _ in calendar.due(at("2026-11-24 10:01")):
            self.assertEqual(self.run_due("2026-11-24 10:02")[0], 0)
        self.assertEqual(self.log()[0]["event"], "poll")

    def test_listing_shows_past_and_next(self):
        self.event("disk", "when: every 5m\nrun: echo ok")
        self.event("standup", "when: 0 9 * * 1-5", "What is open?")
        self.event("party", "when: 2026-11-01 20:00", "Too late.")
        self.event("typo", "when: tomorrow", "x")
        self.run_due("2026-11-24 10:05")
        shown = calendar.listing(at("2026-11-24 10:06"))
        past, coming = shown.split("# next\n")
        self.assertIn("disk  ok  ok", past)
        self.assertEqual([line.split("  ")[1] for line in coming.splitlines()], ["disk", "standup", "party", "typo"])
        self.assertIn("2026-11-25 09:00  standup  (0 9 * * 1-5)", coming)
        self.assertIn("never again  party", coming)
        self.assertIn("bad `when`", coming)

    def test_listing_distinguishes_overdue_from_due_this_minute(self):
        self.event("old", "when: every 15m")
        self.event("new", "when: 2026-11-24 12:00")
        self.event("later", "when: 2026-11-24 12:01")
        shown = calendar.listing(at("2026-11-24 12:00")).splitlines()
        self.assertIn("now  old  (every 15m)  105m late", shown)
        self.assertIn("now  new  (2026-11-24 12:00)", shown)
        self.assertEqual(sum("late" in row.split() for row in shown), 1)


class Serve(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider([])
        self.server = HTTPServer(("127.0.0.1", 0), serve.handler(KEY, self.fake))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, path, body, headers=None):
        headers = {"Authorization": f"Bearer {KEY}"} if headers is None else headers
        request = urllib.request.Request(self.url + path, json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_a_request_gets_a_reply_in_the_shape_of_the_api(self):
        self.fake.script = [reply(text("four"), usage=(10, 2, 0, 0)), reply(text("five"), usage=(10, 2, 0, 0))]
        status, body = self.post("/chat/completions", {"model": "auto", "messages": [
            {"role": "system", "content": "ignored"}, {"role": "user", "content": "2+2?"}]})
        self.assertEqual((status, body["choices"][0]["message"]), (200, {"role": "assistant", "content": "four"}))
        self.assertEqual(body["usage"], {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
        self.assertEqual([r["messages"][-1]["content"] for r in self.fake.requests], ["2+2?"])

    def test_the_same_user_is_one_session(self):
        self.fake.script = [reply(text("Hello Ada.")), reply(text("Ada.")), reply(text("Who?"))]
        for user, said in (("ada", "I am Ada."), ("ada", "Who am I?"), ("bob", "Who am I?")):
            self.assertEqual(self.post("/chat/completions", {"user": user, "messages": [{"role": "user", "content": said}]})[0], 200)
        self.assertEqual([len(r["messages"]) for r in self.fake.requests], [1, 3, 1])

    def test_refusals(self):
        ask = {"messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(self.post("/chat/completions", ask, {})[0], 401)
        self.assertEqual(self.post("/chat/completions", ask, {"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.post("/models", ask)[0], 404)
        self.assertEqual(self.post("/messages", ask)[0], 404)  # one shape: the chat completions of OpenAI
        self.assertEqual(self.post("/chat/completions", {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]})[0], 400)
        self.assertEqual(self.post("/chat/completions", {"messages": []})[0], 400)
        self.assertEqual(self.fake.requests, [])
        with self.assertRaises(SystemExit):  # no key, no server
            os.environ.pop("MOTE_KEY", None)
            serve.serve()

    def test_pictures_reach_the_model(self):
        png = "iVBORw0KGgo="
        source = {"type": "base64", "media_type": "image/png", "data": png}
        self.fake.script = [reply(text("a dog")), reply(text("a bird"))]
        self.post("/chat/completions", {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "And this?"}, {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}}]}]})
        status, _ = self.post("/chat/completions", {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.com/bird.png"}}]}]})  # a picture and no text
        sent = [r["messages"][-1]["content"] for r in self.fake.requests]
        self.assertEqual(sent[0], [{"type": "image", "source": source}, {"type": "text", "text": "And this?"}])
        self.assertEqual((status, sent[1]), (200, [{"type": "image", "source": {"type": "url", "url": "https://example.com/bird.png"}}]))
        from mote.providers.openai import chat  # and the other provider gets them as it wants them
        self.assertEqual(chat("s", [{"role": "user", "content": sent[1]}])[1]["content"][0],
                         {"type": "image_url", "image_url": {"url": "https://example.com/bird.png"}})

    def stream(self, path, user):
        body = {"stream": True, "user": user, "messages": [{"role": "user", "content": "hi"}]}
        request = urllib.request.Request(self.url + path, json.dumps(body).encode(), {"Authorization": f"Bearer {KEY}"})
        with urllib.request.urlopen(request, timeout=30) as r:
            self.assertEqual(r.headers["Content-Type"], "text/event-stream")
            return r.read().decode()

    def test_a_stream_in_the_openai_shape(self):
        self.fake.script = [reply(text("Hel"), text("lo"), usage=(10, 2, 0, 0))]
        raw = self.stream("/chat/completions", "s1")
        self.assertTrue(raw.endswith("data: [DONE]\n\n"))
        chunks = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual([c["choices"][0]["delta"] for c in chunks], [{"role": "assistant"}, {"content": "Hel"}, {"content": "lo"}, {}])
        self.assertEqual([c["choices"][0]["finish_reason"] for c in chunks], [None, None, None, "stop"])
        self.assertEqual(chunks[-1]["usage"]["completion_tokens"], 2)

    def test_a_stream_that_fails_says_so(self):
        from mote import providers

        class Down:
            name = "fake"

            def request(self, *args):
                raise providers.Unreachable("no route")

        self.server.RequestHandlerClass = serve.handler(KEY, Down())
        raw = self.stream("/chat/completions", "s4")
        self.assertIn("no route", raw)
        self.assertTrue(raw.endswith("data: [DONE]\n\n"))

    def test_a_calendar_event_can_tell_another_mote(self):
        """The meta case: what an event said arrives at `mote serve` as a prompt."""
        self.fake.script = [reply(text("noted")), reply(text("noted again"))]
        (calendar.DIR).mkdir(exist_ok=True)
        (calendar.DIR / ".env").write_text(f"KEY={KEY}\n")
        try:
            calendar.post(self.url + "/chat/completions", "disk", "91% full")
            calendar.post(self.url + "/chat/completions", "disk", "92% full")
        finally:
            (calendar.DIR / ".env").unlink()
        self.assertEqual([r["messages"][-1]["content"].split(")\n\n")[-1] for r in self.fake.requests], ["91% full", "92% full"])
        self.assertEqual(len(self.fake.requests[1]["messages"]), 3)  # both came from calendar/disk: one session


class NoGit(unittest.TestCase):
    def mote(self, *args):
        env = {**os.environ, "MOTE_HOME": self.home}
        return subprocess.run([sys.executable, "-m", "mote.cli", *args], capture_output=True, text=True, env=env)

    def test_a_new_home_has_no_git_until_asked(self):
        self.home = os.path.join(tempfile.mkdtemp(), "home")
        self.assertEqual(self.mote("home").stdout.strip(), os.path.realpath(self.home))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".git")))
        self.assertTrue(os.path.isdir(os.path.join(self.home, "calendar")))
        Path(self.home, "skills/.env").write_text("TOKEN=supersecret\n")
        self.assertIn("now under git", self.mote("git").stdout)
        self.assertIn("already", self.mote("git").stdout)
        tracked = subprocess.run(["git", "-C", self.home, "ls-files"], capture_output=True, text=True).stdout
        self.assertNotIn(".env", tracked.replace(".gitignore", ""))

    def test_no_commit_reaches_a_repo_above_the_home(self):
        above = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", above], check=True)
        self.home = os.path.join(above, "home")
        self.mote("home")
        Path(self.home, "BODY.md").write_text("a fact\n")
        subprocess.run([sys.executable, "-c", "from mote import home; home.commit('a turn')"], env={**os.environ, "MOTE_HOME": self.home})
        self.assertEqual(subprocess.run(["git", "-C", above, "log", "--oneline"], capture_output=True, text=True).stdout, "")
        self.assertEqual(subprocess.run(["git", "-C", above, "diff", "--cached", "--name-only"],
                                        capture_output=True, text=True).stdout, "")


class Shot(unittest.TestCase):
    def test_only_web_addresses(self):
        from mote.fetch import address
        self.assertEqual(address("file:///etc/passwd"), "https://file:///etc/passwd")
        self.assertEqual(address("example.com"), "https://example.com")


class StartingBody(unittest.TestCase):
    def test_the_harness_file_names_every_command_and_the_prompt_points_at_it(self):
        import re
        from mote import cli
        harness = (Path(home.__file__).parent / "HARNESS.md").read_text()
        commands = set(re.findall(r"^mote ([a-z]+)", cli.__doc__, re.M))
        self.assertGreater(len(commands), 10)
        self.assertEqual([c for c in sorted(commands) if f"`mote {c}" not in harness], [])
        self.assertIn("`mote --json`", harness)
        prompt = home.system_prompt(home.config(), "/tmp", [])
        self.assertIn(f"{home.SRC}/mote/HARNESS.md", prompt)
        for subject in ("BODY.md", "skills/", "problems/", "calendar/", "mote state plan", "Secrets", "SOUL.md", "sessions/"):
            self.assertIn(subject, prompt)  # one line for each, so the agent knows it is there
        # What keeps the steps of a long task few and their results small. A prompt without these was tried (#104):
        # twelve real tasks cost twice the tokens. A test fails when one of them leaves, so that it is measured first.
        from mote import tools
        for rule in ("ask for only what you need: grep, head or jq in place of a whole file", "one command in place of three",
                     "independent calls in the same step", "deletes, overwrites, sends or spends", "Before a task, search for its subject first"):
            self.assertIn(rule, prompt)
        self.assertIn("Calls in one reply run at the same time: chain dependent commands with &&.", tools.SCHEMAS[0]["description"])
        self.assertIn("Long output is cut in the middle", tools.SCHEMAS[0]["description"])
        self.assertIn("goes on in the background, and its result comes to you when it ends", tools.SCHEMAS[0]["description"])
        self.assertNotIn("nohup", tools.SCHEMAS[0]["description"])  # the harness puts a long command in the background itself
        self.assertNotIn("`timeout`", (Path(home.__file__).parent / "HARNESS.md").read_text())  # the bash tool takes none
        self.assertIn("300 lines from `offset`", tools.SCHEMAS[1]["description"])
        self.assertIn("must occur exactly once", tools.SCHEMAS[2]["description"])
        for heading in ("## BODY.md", "## Skills", "## Problems", "## Calendar", "## Plan, display and state", "## Secrets", "## Other motes",
                        "## Sessions of several", "## Sessions with people", "## Scripts", "## Reflection"):
            self.assertIn(heading, harness)  # and a part to read for each

    def test_a_new_home_starts_with_an_empty_memory(self):
        fresh = os.path.join(tempfile.mkdtemp(), "home")
        code = "from mote import home; home.init(); print(len(home.system_prompt(home.config(), '/tmp', [])))"
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env={**os.environ, "MOTE_HOME": fresh}).stdout
        self.assertEqual(Path(fresh, "BODY.md").read_text(), "# The user and their setup\n(nothing yet)\n")
        self.assertEqual(sorted(p.name for p in Path(fresh).iterdir() if p.is_dir()), ["calendar", "connectors", "sessions", "skills", "users"])
        self.assertLess(int(out), 3300)  # the fixed part of every request: it was 5,700 characters with the text of the harness in the prompt


class Models(unittest.TestCase):
    """Several providers side by side: a name in `models` brings its provider, address and key."""
    MODELS = {"deepseek": {"provider": "openai", "base_url": "https://fire.example/v1", "model": "accounts/deepseek-v4",
                           "key": "FIREWORKS_API_KEY"},
              "gpt": {"provider": "openai", "base_url": "https://router.example/v1", "key": "ROUTER_KEY"}}

    def setUp(self):
        self.stored = (home.HOME / "config.json").read_text()
        (home.HOME / "config.json").write_text(json.dumps({**json.loads(self.stored), "models": self.MODELS}))
        self.addCleanup((home.HOME / "config.json").write_text, self.stored)

    def test_a_name_brings_its_settings_and_any_other_name_is_a_model(self):
        cfg = home.config()
        picked = home.choose(cfg, "deepseek")
        self.assertEqual((picked["provider"], picked["base_url"], picked["model"]),
                         ("openai", "https://fire.example/v1", "accounts/deepseek-v4"))
        self.assertEqual(home.choose(cfg, "gpt")["model"], "gpt")  # an entry with no `model` is its own name
        for main in (None, "auto", cfg["model"]):
            self.assertIs(home.choose(cfg, main), cfg)
        with self.assertRaises(LookupError) as wrong:  # never a silent run on another model
            home.choose(cfg, "claude-sonnet-5-5")
        self.assertIn("auto, " + cfg["model"] + ", deepseek, gpt", str(wrong.exception))

    def test_the_request_goes_to_that_server_with_that_key(self):
        from unittest import mock
        from mote.providers.openai import Provider
        from test_anthropic import Opener
        from test_openai import stream
        opener = Opener(stream({"content": "ok"}))
        cfg = home.choose(home.config(), "deepseek")
        with mock.patch.dict(os.environ, {"FIREWORKS_API_KEY": "fw-secret-1234", "OPENAI_API_KEY": "sk-other"}):
            Provider(cfg, opener=opener).request("s", [{"role": "user", "content": "hi"}], [], cfg, lambda *t: None)
            sent = opener.requests[0]
            self.assertEqual(sent["url"], "https://fire.example/v1/chat/completions")
            self.assertEqual(sent["headers"]["authorization"], "Bearer fw-secret-1234")
            self.assertEqual(sent["body"]["model"], "accounts/deepseek-v4")
            from mote import secrets, tools  # and no shell command gets that key, by its name or by its value
            c = tools.Ctx(cwd="/tmp", cfg=cfg)
            self.assertNotIn("FIREWORKS_API_KEY", c.vault.env("true"))
            self.assertEqual(c.vault.scrub("x fw-secret-1234"), "x $FIREWORKS_API_KEY")

    def test_serve_takes_the_name_from_the_request_and_refuses_one_it_does_not_know(self):
        fake = FakeProvider([reply(text("a")), reply(text("b")), reply(text("c"))])
        server = HTTPServer(("127.0.0.1", 0), serve.handler(KEY, fake))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        seen = []
        for model in ("deepseek", "auto", None, "not-in-the-list"):
            body = {"messages": [{"role": "user", "content": "hi"}], "stream": model == "not-in-the-list",
                    **({"model": model} if model else {})}
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions",
                                             json.dumps(body).encode(), {"Authorization": f"Bearer {KEY}"})
            try:
                with urllib.request.urlopen(request, timeout=30) as r:
                    seen.append((r.status, json.loads(r.read())["model"]))
            except urllib.error.HTTPError as e:
                seen.append((e.code, json.loads(e.read())["error"]["message"][:28]))
        main = home.config()["model"]
        self.assertEqual(seen, [(200, "accounts/deepseek-v4"), (200, main), (200, main), (404, "no model 'not-in-the-list'. ")])
        self.assertEqual(len(fake.requests), 3)

    def test_the_command_line_refuses_a_name_it_does_not_know(self):
        run = subprocess.run([sys.executable, "-m", "mote.cli", "-m", "deepsek", "hi"], capture_output=True, text=True,
                             env={**os.environ, "MOTE_HOME": str(home.HOME)})
        self.assertEqual(run.returncode, 1)
        self.assertIn("mote: no model 'deepsek'. The names are: auto, ", run.stderr)

    def test_a_calendar_event_with_a_name_nobody_knows_fails_and_calls_no_model(self):
        (calendar.DIR).mkdir(exist_ok=True)
        event = calendar.DIR / "typo.md"
        event.write_text("---\nwhen: every 1m\nmodel: deepsek\n---\nhello\n")
        os.utime(event, (at("2026-11-24 10:00").timestamp(),) * 2)
        self.addCleanup(event.unlink)
        lines = []
        code = calendar.run_due(at("2026-11-24 10:01"), FakeProvider([]), lambda *a: None, lines.append)
        self.assertEqual(code, 1)
        self.assertIn("typo  failed  LookupError: no model 'deepsek'", lines[-1])


class State(unittest.TestCase):
    """One object that says what the agent does now, and the patches that keep a client's copy the same."""
    def run_json(self, script, lines):
        from mote import cli
        from mote.agent import Agent
        self.fake, events = FakeProvider(script), []
        agent = Agent(home.config(), provider=self.fake)
        agent.ctx.cwd = tempfile.mkdtemp()
        cli.stream(agent, [json.dumps(line) + "\n" for line in lines], events.append)
        return agent, events

    def test_patches_build_the_same_object_as_the_file_and_show_each_step(self):
        from fake import call
        from mote import state
        agent, events = self.run_json(
            [reply(text("Looking."), call("bash", {"cmd": "grep -c x /dev/null"}, id="t1"), call("read", {"path": "/no/file"}, id="t2")),
             reply(text("Done: nothing there."))], [{"type": "prompt", "text": "look"}])
        seen, copies = {}, []
        for event in events:
            if event["type"] == "state":
                seen = state.merge(seen, event["patch"])
                copies.append(seen)
        self.assertEqual(seen, state.read(agent.path))  # a client that only got patches has the whole state
        self.assertEqual(seen, json.loads(agent.path.with_suffix(".state.json").read_text()))
        self.assertEqual((copies[0]["state"], copies[0]["session"], "tool_calls" in copies[0]), ("running", agent.path.stem, False))
        running = next(c for c in copies if c.get("tool_calls", {}).get("t1", {}).get("status") == "in_progress")
        self.assertEqual(running["tool_calls"]["t1"]["kind"], "search")
        self.assertEqual(running["tool_calls"]["t1"]["title"], "grep -c x /dev/null")
        self.assertEqual(running["state"], "running")
        self.assertEqual((seen["state"], seen["stop"]), ("idle", "end_turn"))
        calls = seen["tool_calls"]
        self.assertEqual({k: (v["kind"], v["status"]) for k, v in calls.items()},
                         {"t1": ("search", "failed"), "t2": ("read", "failed")})  # grep found nothing; the file is not there
        self.assertTrue(all(v["at"] <= v["ended"] for v in calls.values()))  # each step has its times
        self.assertEqual([m["text"] for m in seen["messages"].values()], ["Looking.", "Done: nothing there."])
        self.assertEqual(seen["usage"]["out"], 10)
        self.assertGreaterEqual(seen["at"], seen["since"])
        times = [c["at"] for c in copies]
        self.assertEqual(times, sorted(set(times)))  # every change has a later `at` than the one before

    def test_a_new_turn_starts_clean_and_the_plan_stays(self):
        from fake import call
        from mote import state
        plan = "1. find it (done)\n2. fix it"
        setter = f"{sys.executable} -m mote.cli state plan '{plan}' && {sys.executable} -m mote.cli state display '{{\"image\": \"a.png\"}}'"
        agent, events = self.run_json([reply(call("bash", {"cmd": setter}, id="t1")), reply(text("one")), reply(text("two"))],
                                      [{"type": "prompt", "text": "first"}, {"type": "prompt", "text": "second"}])
        result = self.fake.requests[1]["messages"][-1]["content"][0]  # what the model got back from its command
        self.assertEqual((result["is_error"], result["content"]), (False, "plan set\ndisplay set"))
        patches = [e["patch"] for e in events if e["type"] == "state"]
        self.assertTrue(any(p.get("plan") == plan and p.get("display") == {"image": "a.png"} for p in patches))  # the client hears of it
        final = state.read(agent.path)
        self.assertEqual((final["plan"], final["display"]), (plan, {"image": "a.png"}))
        self.assertEqual([m["text"] for m in final["messages"].values()], ["two"])
        self.assertNotIn("tool_calls", final)
        mote = lambda *args: subprocess.run([sys.executable, "-m", "mote.cli", "state", *args], capture_output=True, text=True,
                                            env={**os.environ, "MOTE_HOME": str(home.HOME), "MOTE_SESSION": str(agent.path)})
        mote("display", '{"board": "start", "turn": "white", "last": {"from": "e2", "to": "e4"}}')
        self.assertNotIn("image", state.read(agent.path)["display"])  # a display is set whole: no key of the old one stays
        changed = mote("diff", '{"turn": "black", "last": {"to": null}, "check": true}')  # only what is different
        self.assertEqual((changed.returncode, changed.stdout, changed.stderr), (0, "display changed\n", ""))
        self.assertEqual(state.read(agent.path)["display"], {"board": "start", "turn": "black", "last": {"from": "e2"}, "check": True})
        self.assertEqual(state.read(agent.path)["plan"], plan)  # a diff of the display touches nothing else
        refused = mote("diff", "just text")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("takes a JSON object", refused.stderr)
        self.assertEqual(state.read(agent.path)["display"]["turn"], "black")
        self.assertEqual(state.kind("bash", {"cmd": "rm -rf build"}), "delete")
        self.assertEqual(state.kind("bash", {"cmd": "mote fetch example.com"}), "fetch")
        self.assertEqual(state.kind("bash", {"cmd": "npm test"}), "execute")
        self.assertEqual(state.kind("mcp", {"server": "x"}), "other")

    def test_the_newest_thought_is_in_the_state_and_a_new_turn_clears_it(self):
        from fake import call
        from mote import state
        thinking = lambda s: {"type": "thinking", "thinking": s, "signature": "sig"}
        agent, events = self.run_json(
            [reply(thinking("The bug is in the total."), call("bash", {"cmd": "true"}, id="t1")),
             reply(thinking("Now the tests."), text("Fixed.")), reply(text("Hello."))],
            [{"type": "prompt", "text": "fix it"}])
        thoughts = [e["patch"]["thought"]["text"] for e in events if e["type"] == "state" and e["patch"].get("thought")]
        # Each request starts a new thought. It comes in pieces, and the state is not written for each piece.
        self.assertEqual(thoughts, ["The", "The bug is in the total.", "Now", "Now the tests."])
        seen = state.read(agent.path)
        self.assertEqual((seen["state"], seen["thought"]["text"]), ("idle", "Now the tests."))
        self.assertNotIn("thought", [e["type"] for e in events])  # a thought is state, not an event of its own
        agent.turn("and hello")
        self.assertNotIn("thought", state.read(agent.path))

    def test_continue_and_session_each_work_with_and_without_json(self):
        env = {**os.environ, "MOTE_HOME": str(home.HOME)}
        run = lambda *args, **more: subprocess.run([sys.executable, "-m", "mote.cli", *args], capture_output=True, text=True, env=env, **more)
        self.assertIn("no session nope", run("--session", "nope", "hi").stderr)  # was ignored without --json
        self.assertIn("no session nope", run("--json", "--session", "nope", input="").stderr)
        (home.HOME / "sessions" / "calendar.jsonl").write_text('{"event": "x"}\n')  # the log of the calendar is no session
        newest = home.last_session().stem
        first = json.loads(run("--json", "-c", input="").stdout.splitlines()[0])  # was ignored with --json
        self.assertEqual((first["type"], first["id"]), ("session", newest))

    def test_a_run_can_keep_its_sessions_and_its_temporary_files_in_folders_of_its_own(self):
        own = Path(tempfile.mkdtemp(prefix="mote-own-"))
        (own / "p").mkdir()
        self.assertEqual(home.sessions(), home.HOME / "sessions")
        self.assertNotIn(home.HOME, home.tmp().parents)  # the temporary files are no part of the home
        with mock.patch.dict(os.environ, {"MOTE_SESSIONS": str(own / "s"), "TMPDIR": str(own / "p")}), \
                mock.patch.object(tempfile, "tempdir", None):  # tempfile reads TMPDIR once
            self.assertEqual((home.new_session_path().parent, home.tmp()), (own.resolve() / "s", own.resolve() / "p" / f"mote-{os.getuid()}"))
            self.assertEqual(home.tmp().stat().st_mode & 0o777, 0o700)
            self.assertIsNone(home.last_session())  # the sessions of the home are not this run's

    def test_a_run_can_be_given_fewer_of_the_homes_tools_and_never_more(self):
        from mote import cli
        config = home.HOME / "config.json"
        self.addCleanup(config.write_text, config.read_text())
        def tools(given, *flag):
            (home.HOME / "config.json").write_text(json.dumps({"tools": given, "owner": "Ada Lovelace (Analytical Engines)"}))
            with mock.patch.object(sys, "argv", ["mote", *flag, "hi"]), mock.patch("mote.agent.Agent", side_effect=lambda cfg, **more: sys.exit(cfg["tools"])):
                with self.assertRaises(SystemExit) as stopped:
                    cli.main()
            return stopped.exception.code
        self.assertEqual(tools(["bash", "read", "edit", "mcp"], "--tools", "bash,mcp"), ["bash", "mcp"])  # no file tools: every file goes through the shell
        self.assertEqual(tools(["mcp"], "--tools", "bash,mcp"), ["mcp"])  # a home without a shell is not given one
        self.assertEqual(tools(["bash", "read"], "--tools", ""), [])
        self.assertEqual(tools(["bash", "read"]), ["bash", "read"])

    def test_a_continued_session_over_the_limit_is_cut_down_before_its_first_call(self):
        from mote.agent import Agent
        first = Agent(home.config(), provider=FakeProvider([reply(text("one"), usage=(900, 5, 0, 0))]))
        first.turn("go")
        fake = FakeProvider([reply(text("## Goal\nship")), reply(text("two"))])
        again = Agent({**home.config(), "compact_at": 500, "keep_recent": 0}, resume=first.path, provider=fake)
        self.assertEqual(again.context, 900)  # the size of the last turn, from the state beside the session
        again.turn("and now?")
        self.assertIn("cut down to a summary", fake.requests[0]["messages"][-1]["content"])  # the summary is asked for first
        after = fake.requests[1]["messages"]  # and the turn itself reads the summary, not the history
        self.assertEqual((len(after), "## Goal\nship" in after[0]["content"]), (1, True))

    def test_usage_counts_what_the_sessions_left_on_disk(self):
        from fake import call
        from mote.agent import Agent
        from mote.usage import usage
        from mote.cli import is_command as cli_is_command
        before = usage()
        calls = [call("bash", {"cmd": "cd /tmp && mote fetch example.com; mote recall deploy | head"}), call("read", {"path": "/no/file"}),
                 call("mcp", {"server": "browser", "tool": "open", "args": {}}), call("bash", {"cmd": "echo remote fetch nothing"})]
        agent = Agent(home.config(), provider=FakeProvider([reply(*calls, usage=(100, 7, 40, 3)), reply(text("done"), usage=(200, 9, 0, 0))]))
        agent.turn("look at the page")
        now = usage()
        grew = lambda key: {k: v - before[key].get(k, 0) for k, v in now[key].items() if v != before[key].get(k, 0)}
        self.assertEqual([now[k] - before[k] for k in ("sessions", "turns", "model_calls")], [1, 1, 2])
        self.assertEqual(grew("tokens"), {"in": 300, "out": 16, "read": 40, "write": 3})
        self.assertEqual(grew("tools"), {"bash": 2, "read": 1, "mcp": 1})
        self.assertEqual(grew("commands"), {"fetch": 1, "recall": 1})  # the mote commands in the agent's shell, and no other word
        self.assertEqual(grew("servers"), {"browser": 1})
        self.assertEqual(usage(1)["sessions"], now["sessions"] - len(list((home.HOME / "sessions").glob("9999*-*.jsonl"))))
        (home.HOME / "sessions" / "19990101-000000-old1.jsonl").write_text('{"system": "s", "model": "m"}\n{"role": "user", "content": "hi"}\nhalf a li')
        self.assertEqual((usage()["turns"], usage(30)["turns"]), (now["turns"] + 1, now["turns"]))  # an old session is out of the last days
        self.assertTrue(cli_is_command(["usage"]) and cli_is_command(["usage", "7"]) and not cli_is_command(["usage", "of", "tokens"]))

    def test_a_long_turn_ends_with_a_reflection_that_is_inside_the_turn_and_not_shown(self):
        from fake import call
        from mote import state
        from mote.agent import LEARN, Agent
        from mote.cli import run_turn
        work = [reply(call("bash", {"cmd": "true"})) for _ in range(3)]
        fake = FakeProvider([*work, reply(text("the answer")), reply(call("edit", {"path": str(home.HOME / "skills/learned/SKILL.md"), "new": "---\nname: learned\n---\n\nkept"})),
                             reply(text("kept one thing")), reply(text("short"))])
        agent, events = Agent({**home.config(), "learn_after": 3}, provider=fake), []
        agent.sink = events.append
        self.addCleanup(lambda: (home.HOME / "skills/learned/SKILL.md").unlink())
        self.assertEqual(run_turn(agent, "do the work"), 0)
        self.assertEqual(agent.answer, "the answer")  # the reflection does not change what the user is told
        self.assertEqual((home.HOME / "skills/learned/SKILL.md").read_text().split("\n\n")[1], "kept")  # and it can write
        self.assertEqual(agent.messages[-4]["content"], LEARN.format(lines=300, cap=8000))
        self.assertIn("Never shorten existing text to fit", agent.messages[-4]["content"])
        shown = [e.get("text") for e in events]
        self.assertIn("reflecting", shown)
        self.assertNotIn("kept one thing", " ".join(map(str, shown)))
        said = [m["text"] for m in state.read(agent.path)["messages"].values()]
        self.assertEqual(said, ["the answer"])  # the state keeps the answer, not the line of the reflection
        # A client ends its turn at idle, and may close or kill there: so there is one idle for one prompt, after the
        # reflection, and no second running that nobody asked for. Its stop is that of the answer.
        patches = [e["patch"] for e in events if e.get("type") == "state"]
        self.assertEqual([p["state"] for p in patches if "state" in p], ["running", "idle"])
        self.assertEqual((patches[-1]["state"], patches[-1]["stop"], patches[-1]["usage"]["in"]), ("idle", "end_turn", 60))  # six requests of 10
        answered = next(i for i, p in enumerate(patches) if "messages" in p and p["messages"])
        learned = next(i for i, p in enumerate(patches) if any(c.get("kind") == "edit" for c in (p.get("tool_calls") or {}).values()))
        self.assertLess(answered, learned)  # the answer is in the state before the looking back starts
        self.assertEqual(run_turn(agent, "hi"), 0)  # a turn with fewer calls has none
        self.assertEqual((agent.answer, len(fake.requests)), ("short", 7))
        self.assertEqual(home.DEFAULTS["learn_after"], 8)

    def test_reflection_gives_the_read_limits_after_the_initial_prompt_was_compacted(self):
        from fake import call
        from mote import tools
        from mote.agent import Agent
        fake = FakeProvider([reply(call("bash", {"cmd": "true"}), usage=(900, 5, 0, 0)),
                             reply(text("work done")), reply(text("answer")), reply(text("nothing to keep"))])
        cfg = {**home.config(), "output_cap": 1234, "learn_after": 1, "compact_at": 500, "keep_recent": 0}
        agent = Agent(cfg, provider=fake)
        agent.turn("initial prompt")
        messages = fake.requests[-1]["messages"]
        self.assertEqual(agent.summary, "work done")
        self.assertNotIn("initial prompt", str(messages))
        self.assertIn(f"{tools.READ_LINES} lines and 1234 characters", messages[-1]["content"])
        self.assertEqual(agent.answer, "answer")

    def test_a_stop_during_the_reflection_ends_it_and_not_the_turn(self):
        from fake import call
        from mote import state
        from mote.agent import Agent
        from mote.cli import run_turn

        class Stopped(FakeProvider):  # the person stops while the model is asked to look back
            def request(self, system, messages, tools, cfg, on_text, retry_after_text=False):
                if not self.script:
                    raise KeyboardInterrupt
                return super().request(system, messages, tools, cfg, on_text)

        agent = Agent({**home.config(), "learn_after": 2}, provider=Stopped([reply(call("bash", {"cmd": "true"}), call("bash", {"cmd": "true"})), reply(text("done"))]))
        agent.sink = lambda e: None
        self.assertEqual(run_turn(agent, "two steps"), 0)
        now = state.read(agent.path)
        self.assertEqual((agent.answer, now["state"], now["stop"]), ("done", "idle", "end_turn"))  # the answer was given: the turn ended well
        short = Agent({**home.config(), "learn_after": 2}, provider=FakeProvider([reply(call("bash", {"cmd": "true"}), call("bash", {"cmd": "true"})), reply(text("cut"), stop="max_tokens")]))
        short.sink = lambda e: None
        short.turn("two steps, and an answer that is cut off")
        self.assertEqual(len(short.provider.requests), 2)  # no looking back after an answer that did not end well

    def test_idle_messages_in_one_clock_tick_keep_their_order(self):
        from mote import serve, state
        with mock.patch("time.time", return_value=1700000000.0):
            _, _, agent = serve.answer("start", [], "sample", provider=FakeProvider([reply(text("first"))]))
            serve.say("sample", "second")
            serve.say("sample", "third")
            messages = state.read(agent.path)["messages"].values()
            self.assertEqual(len({m["at"] for m in messages}), 3)
            self.assertEqual([m["text"] for m in sorted(messages, key=lambda m: m["at"])], ["first", "second", "third"])
            self.assertIn("last word: mine · third", serve.sessions())

    def test_the_agent_knows_its_sessions_and_can_write_to_one_unasked(self):
        from mote import serve, state
        from mote.cli import is_command as cli_is_command
        ok, said, agent = serve.answer("can you look at the invoice?", [], "frodo", provider=FakeProvider([reply(text("I will, tomorrow."))]))
        self.assertEqual((ok, said, state.read(agent.path)["user"]), (True, "I will, tomorrow.", "frodo"))
        line = next(row for row in serve.sessions().splitlines() if row.startswith("frodo · "))
        self.assertIn("idle · quiet 0.0h · last word: mine · I will, tomorrow.", line)
        self.assertEqual(serve.say("frodo", "The invoice is paid."), "sent to frodo")
        now = state.read(agent.path)
        self.assertEqual((now["state"], now["stop"], max(now["messages"].values(), key=lambda m: m["at"])["text"]), ("idle", "said", "The invoice is paid."))
        ok, said, again = serve.answer("thanks", [], "frodo", provider=(fake := FakeProvider([reply(text("Any time."))])))
        self.assertEqual(again.path, agent.path)  # the same chat, and the model has in its history what it wrote unasked
        self.assertIn("without being asked: The invoice is paid.)", json.dumps(fake.requests[-1]["messages"]) if hasattr(fake, "requests") else json.dumps(again.messages))
        self.assertEqual(serve.say("sam", "Second breakfast is at eleven."), "sent to sam")  # a new chat, started by the agent
        sam = serve.session("sam")
        self.assertEqual(json.loads(sam.read_text().splitlines()[1])["role"], "user")  # a history starts with a user message
        self.assertIn("sam · idle", serve.sessions())
        ok, said, _ = serve.answer("what time?", [], "sam", provider=FakeProvider([reply(text("Eleven."))]))
        self.assertEqual((ok, said), (True, "Eleven."))
        state.change(sam, {"state": "running"})
        self.assertEqual(serve.say("sam", "again"), "sam is in a turn now: it gets this after its next tool calls")
        state.change(sam, {"state": "idle", "inbox": None})
        self.assertTrue(cli_is_command(["sessions"]) and cli_is_command(["sessions", "say", "sam", "hello", "there"]))
        self.assertFalse(cli_is_command(["sessions", "with", "sam"]) or cli_is_command(["say", "hello", "to", "sam"]))

    def test_a_run_in_a_turn_is_listed_and_gets_what_another_session_says_to_it(self):
        from mote import serve, state
        from mote.agent import Agent
        from fake import call
        agent = Agent(home.config(), provider=(fake := FakeProvider([reply(text("I wait for the code.")), reply(call("bash", {"cmd": "true"})), reply(text("signed in")), reply(text("done"))])))
        agent.sink = lambda e: None
        agent.turn("sign in")
        self.assertNotIn(agent.path.stem, serve.sessions())  # a run that ended is no session to write to
        state.change(agent.path, {"state": "running", "since": time.time() - 120, "plan": "wait for the login code"})
        self.assertIn(f"{agent.path.stem} · running 2m · wait for the login code", serve.sessions())
        with mock.patch.dict(os.environ, {"MOTE_SESSION": str(agent.path)}):
            self.assertNotIn(agent.path.stem, serve.sessions())  # not to itself
        self.assertEqual(serve.say(agent.path.stem, "the code is 1234"), f"{agent.path.stem} is in a turn now: it gets this after its next tool calls")
        agent.turn("go on")
        heard = fake.requests[-1]["messages"][-1]["content"][-1]["text"]  # after the result of the tool call, as a message of a client is
        self.assertTrue(heard.startswith("(Sent to this session with `mote sessions say` from a terminal") and heard.endswith("the code is 1234"), heard)
        self.assertEqual(state.read(agent.path).get("inbox", {}), {})  # said once
        state.change(agent.path, {"state": "running"})
        serve.say(agent.path.stem, "too late")
        agent.turn("anything else?")  # a turn with no tool call: it ends before it looks
        self.assertIn("too late", json.dumps(agent.messages[-1]))  # kept in the history, for the next turn
        self.assertEqual(state.read(agent.path).get("inbox", {}), {})

    def test_a_session_of_several_says_who_wrote_and_the_agent_may_stay_silent(self):
        from mote import serve, state
        text_, images, name = serve.prompt({"messages": [{"role": "user", "name": "merry", "content": "pippin, are you coming?"}]})
        self.assertEqual((text_, images, name), ("pippin, are you coming?", [], "merry"))
        self.assertEqual(serve.prompt({"messages": [{"role": "user", "content": "hi"}]})[2], "")
        ok, said, agent = serve.answer(text_, [], "the-shire", provider=FakeProvider([reply(text("[SILENT]"))]), name=name)
        self.assertEqual((ok, said), (True, ""))  # the message was for someone else: nobody gets an answer
        self.assertEqual(agent.messages[-2]["content"], "(From the harness, not from the person: this message is from `merry`. users/merry.md, your file on them: nothing yet)\n\nmerry: pippin, are you coming?")  # who wrote, and what the agent keeps on them
        ok, said, agent = serve.answer("mote, when is supper?", [], "the-shire", provider=FakeProvider([reply(text("At six."))]), name="pippin")
        self.assertEqual((ok, said, agent.messages[-2]["content"].split(")\n\n")[-1]), (True, "At six.", "pippin: mote, when is supper?"))
        now = state.read(agent.path)
        self.assertEqual((now["user"], sorted(now["users"])), ("the-shire", ["merry", "pippin"]))
        self.assertIn("the-shire · idle", serve.sessions())
        ok, said, alone = serve.answer("say [SILENT] back to me", [], "bilbo", provider=FakeProvider([reply(text("[SILENT]"))]))
        self.assertEqual((said, "users" in state.read(alone.path), alone.messages[-2]["content"].split(")\n\n")[-1]), ("[SILENT]", False, "say [SILENT] back to me"))  # one writer: as before

    def test_a_cut_of_the_conversation_keeps_the_plan(self):
        from mote import state
        from mote.agent import Agent
        fake = FakeProvider([reply(text("on it"))])
        agent = Agent(home.config(), provider=fake)
        state.change(agent.path, {"plan": "1. ship it"})
        agent.turn("go")
        self.assertEqual(state.read(agent.path)["plan"], "1. ship it")
        fake.script = [reply(text("## Goal\nship")), reply(text("still on it"))]
        agent.cfg, agent.context = {**agent.cfg, "compact_at": 1, "keep_recent": 0}, 5
        agent.turn("and now?")
        self.assertIn("## Plan (`mote state plan` changes it)\n1. ship it", fake.requests[-1]["messages"][0]["content"])

    def test_a_client_writes_its_part_of_the_state_and_the_model_is_told_once(self):
        fake = FakeProvider([reply(text("one")), reply(text("two")), reply(text("three")), reply(text("four")), reply(text("five"))])
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.handler(KEY, fake))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"

        def ask(method, path, body=None, key=KEY, raw=None):
            data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
            try:
                with urllib.request.urlopen(urllib.request.Request(url + path, data, {"Authorization": f"Bearer {key}"}, method=method), timeout=30) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        say = lambda words: ask("POST", "/chat/completions", {"user": "ada", "messages": [{"role": "user", "content": words}]})
        prompt = lambda: fake.requests[-1]["messages"][-1]["content"]  # what the model got as the newest message
        # A client may write before the first prompt, and only its own key.
        status, first = ask("PATCH", "/state?user=ada", {"client": {"user_state": "listening", "shows": ["html", "image"]}})
        self.assertEqual((status, first["client"]), (200, {"user_state": "listening", "shows": ["html", "image"]}))
        self.assertEqual(ask("PATCH", "/state?user=ada", {"plan": "mine now"})[0], 400)
        self.assertEqual(ask("PATCH", "/state?user=ada", {"client": {}, "display": {}})[0], 400)
        self.assertEqual(ask("PATCH", "/state?user=ada", raw=b"not json")[0], 400)
        self.assertEqual(ask("PATCH", "/state?user=ada", raw=b'{"client": NaN}')[0], 400)  # not JSON: a client could not read it back
        self.assertEqual(ask("PATCH", "/state?user=ada", raw=b'{"client": {"n": 1e999}}')[0], 400)
        self.assertEqual(ask("PATCH", "/state?session=20990101-000000-nobody", {"client": {}})[0], 404)  # no session is made by a name
        self.assertEqual(list((home.HOME / "sessions").glob("20990101*")), [])
        self.assertEqual(ask("PATCH", "/state?user=ada", {"client": {}}, key="wrong")[0], 401)
        self.assertEqual(ask("PATCH", "/state", {"client": {}})[0], 404)
        self.assertNotIn("plan", ask("GET", "/state?user=ada")[1])
        # The first prompt of the same user is the same session, and tells the model what the client set.
        time.sleep(1.1)  # in another second: the name of a session starts with the time
        self.assertEqual(say("hello")[0], 200)
        self.assertEqual(prompt(), '(The client app, not the user, set `client` in the state: '
                                   '{"user_state": "listening", "shows": ["html", "image"]})\n\nhello')
        seen = ask("GET", "/state?user=ada")[1]
        mine = serve.session("ada").name.split("-")[-1].split(".")[0]  # the mark of this user in the names of its files
        self.assertEqual((seen["seen"], seen["state"], len(list((home.HOME / "sessions").glob(f"*-{mine}.state.json")))),
                         (seen["client"], "idle", 1))  # the write before the first prompt and the chat are one session
        say("again")
        self.assertEqual(prompt(), "again")  # nothing changed, so nothing is said
        # A patch changes only what it names; null removes a key. The model gets the new whole, once.
        status, later = ask("PATCH", f"/state?session={seen['session']}", {"client": {"user_state": "away", "shows": None}})
        self.assertEqual((status, later["client"], later["seen"]), (200, {"user_state": "away"}, seen["client"]))
        self.assertGreater(later["at"], seen["at"])  # a client that waits for a change hears of it
        say("still there?")
        self.assertEqual(prompt(), '(The client app, not the user, set `client` in the state: {"user_state": "away"})\n\nstill there?')
        self.assertEqual(ask("GET", "/state?user=ada")[1]["seen"], {"user_state": "away"})  # not merged with the older one
        self.assertNotIn("client", ask("PATCH", "/state?user=ada", {"client": None})[1])
        say("and now?")
        self.assertEqual(prompt(), "(The client app, not the user, set `client` in the state: null)\n\nand now?")
        say("last")
        self.assertEqual(prompt(), "last")
        self.assertNotIn("seen", ask("GET", "/state?user=ada")[1])

    def test_a_write_while_the_first_prompt_waits_is_the_same_session(self):
        fake = FakeProvider([reply(text("one")), reply(text("two"))])
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.handler(KEY, fake))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        send = lambda method, path, body: urllib.request.urlopen(urllib.request.Request(
            url + path, json.dumps(body).encode(), {"Authorization": f"Bearer {KEY}"}, method=method), timeout=30).read()
        say = lambda words: send("POST", "/chat/completions", {"user": "eve", "messages": [{"role": "user", "content": words}]})
        with serve.TURN:  # another turn runs, so the first prompt of eve waits
            first = threading.Thread(target=say, args=("hello",))
            first.start()
            time.sleep(1.2)
            send("PATCH", "/state?user=eve", {"client": {"user_state": "listening"}})
        first.join()
        self.assertEqual(fake.requests[0]["messages"][-1]["content"],
                         "(From the harness, not from the person: this message is from `eve`. users/eve.md, your file on them: nothing yet)\n\n" '(The client app, not the user, set `client` in the state: {"user_state": "listening"})\n\nhello')
        say("second")
        self.assertEqual((len(fake.requests[1]["messages"]), fake.requests[1]["messages"][-1]["content"]), (3, "second"))

    def test_a_long_client_is_not_cut_and_a_cut_of_the_conversation_tells_it_again(self):
        from mote import state
        from mote.agent import Agent
        fake = FakeProvider([reply(text("one")), reply(text("## Goal\nship")), reply(text("two")), reply(text("three")), reply(text("four"))])
        agent = Agent(home.config(), provider=fake)
        state.change(agent.path, {"client": {"user_state": "away"}})
        agent.turn("go")
        agent.cfg, agent.context = {**agent.cfg, "compact_at": 1, "keep_recent": 0}, 5
        agent.turn("and now?")  # the conversation is cut down here; the note of the first turn goes with it
        agent.cfg = {**agent.cfg, "compact_at": 10 ** 9}
        self.assertNotIn("seen", state.read(agent.path))
        agent.turn("still there?")
        self.assertEqual(fake.requests[-1]["messages"][-1]["content"],
                         '(The client app, not the user, set `client` in the state: {"user_state": "away"})\n\nstill there?')
        state.change(agent.path, {"client": {"page": "x" * 3000}})
        agent.turn("look")
        told = fake.requests[-1]["messages"][-1]["content"]
        self.assertIn("characters of JSON, too long to put here: `mote state` prints it)\n\nlook", told)
        self.assertNotIn("xxxx", told)

    def test_a_state_line_of_json_sets_the_client_part_and_the_agent_reads_its_own_state(self):
        from fake import call
        from mote import state
        other = home.HOME / "sessions" / "99999999-999999-ffff.jsonl"  # a newer session of somebody else
        state.change(other, {"client": {"secret": "of another chat"}})
        agent, events = self.run_json(
            [reply(call("bash", {"cmd": f"{sys.executable} -m mote.cli state"}, id="t1")), reply(text("I see it."))],
            [{"type": "state", "patch": {"client": {"tapped": "yes"}}}, {"type": "state", "patch": {"display": "not yours"}},
             {"type": "state", "patch": "nor this"}, {"type": "prompt", "text": "go"}])
        self.assertEqual(self.fake.requests[0]["messages"][0]["content"],
                         '(The client app, not the user, set `client` in the state: {"tapped": "yes"})\n\ngo')
        self.assertEqual([e["message"] for e in events if e["type"] == "error"],
                         ["expected a JSON line with type prompt, message, stop or state"] * 2)
        self.assertEqual(events[1]["patch"]["client"], {"tapped": "yes"})  # the write comes back at once, before any turn
        printed = json.loads(self.fake.requests[1]["messages"][-1]["content"][0]["content"])
        self.assertEqual((printed["client"], printed["session"]), ({"tapped": "yes"}, agent.path.stem))  # its own, not the newest
        self.assertNotIn("display", state.read(agent.path))

    def test_serve_gives_the_state_while_a_turn_runs(self):
        from fake import call
        fake = FakeProvider([reply(call("bash", {"cmd": "sleep 1.5"}, id="slow")), reply(text("done"))])
        server = ThreadingHTTPServer(("127.0.0.1", 0), serve.handler(KEY, fake))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"

        def get(query, key=KEY):
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{url}/state?{query}", headers={"Authorization": f"Bearer {key}"}), timeout=30) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        self.assertEqual(get("user=zoe")[0], 404)  # no chat yet
        self.assertEqual(get("user=zoe", "wrong")[0], 401)
        body = json.dumps({"user": "zoe", "messages": [{"role": "user", "content": "wait a bit"}]}).encode()
        post = threading.Thread(target=lambda: urllib.request.urlopen(
            urllib.request.Request(url + "/chat/completions", body, {"Authorization": f"Bearer {KEY}"}), timeout=30).read())
        post.start()
        deadline, now = time.time() + 5, {}
        while time.time() < deadline and now.get("tool_calls", {}).get("slow", {}).get("status") != "in_progress":
            now = get("user=zoe")[1]
        self.assertEqual((now["state"], now["tool_calls"]["slow"]["kind"]), ("running", "execute"))  # read in the middle of the turn
        started = time.time()
        status, later = get(f"user=zoe&at={now['at']}&wait=20")  # waits for the next change, and no longer
        self.assertEqual(status, 200)
        self.assertNotEqual(later["at"], now["at"])
        self.assertLess(time.time() - started, 10)
        post.join()
        status, end = get(f"session={now['session']}")
        self.assertEqual((status, end["state"], end["stop"], list(end["messages"].values())[-1]["text"]), (200, "idle", "end_turn", "done"))
        self.assertEqual(get("session=../../etc/passwd")[0], 404)


if __name__ == "__main__":
    unittest.main()
