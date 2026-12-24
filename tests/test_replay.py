"""Replay tests: the whole loop against a scripted fake provider. No API, no key."""
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["MOTE_HOME"] = tempfile.mkdtemp(prefix="mote-test-")
os.environ["MOTE_OWNER"] = "Ada Lovelace (Analytical Engines)"

from mote import home, secrets  # noqa: E402
from mote.agent import ENDED, HEARD, SUMMARY, UPDATE, Agent  # noqa: E402
from fake import FakeProvider, call, reply, text  # noqa: E402
from mote import tools  # noqa: E402
from mote.providers import StatusError  # noqa: E402

home.init()
home.track()
CFG = home.config()


class Replay(unittest.TestCase):
    def setUp(self):
        self.cwd = os.path.realpath(tempfile.mkdtemp())

    def agent(self, script, resume=None, cfg=CFG):
        self.fake = FakeProvider(script)
        a = Agent(cfg, resume=resume, provider=self.fake)
        a.ctx.cwd = self.cwd
        return a

    def turn(self, agent, prompt):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            spent = agent.turn(prompt)
        self.assertEqual(self.fake.script, [], "the turn ended before the script did")
        return spent

    def result(self, request):
        """The single tool_result a request carries back to the model."""
        (r,) = request["messages"][-1]["content"]
        return r

    def test_text_only_turn(self):
        a = self.agent([reply(text("hello"), usage=(100, 20, 30, 40))])
        spent = self.turn(a, "hi")
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(self.fake.requests[0]["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(dict(spent), {"in": 100, "out": 20, "read": 30, "write": 40})
        self.assertEqual(a.total, spent)
        lines = [json.loads(line) for line in a.path.read_text().splitlines()]
        self.assertEqual(lines[0]["system"], a.system)
        self.assertEqual(lines[1:], [{"role": "user", "content": "hi"},
                                     {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}])
        self.assertEqual(len(a.path.with_suffix(".usage").read_text().splitlines()), 1)

    def test_a_note_is_dim_only_for_a_person_at_a_terminal(self):
        class Stderr(io.StringIO):
            def isatty(self):
                return self.tty
        agent = self.agent([])
        for tty, no_color, dim in ((True, "", True), (True, "1", False), (False, "", False)):
            err = Stderr()
            err.tty = tty
            with contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {"NO_COLOR": no_color}):
                agent.note("  done")
            self.assertEqual(err.getvalue(), "\033[2m  done\033[0m\n" if dim else "  done\n")

    def test_who_writes_is_said_with_their_file_once_and_again_when_it_or_the_person_changes(self):
        from mote import home
        users = home.HOME / "users"
        users.mkdir(exist_ok=True)
        self.addCleanup(lambda: [p.unlink() for p in users.glob("u_*.md")])
        said = lambda: [m["content"] for m in self.fake.requests[-1]["messages"] if m["role"] == "user"][-1]
        who = lambda id, known: f"(From the harness, not from the person: this message is from `{id}`. users/{id}.md, your file on them: {known})\n\n"
        a = self.agent([reply(text("ok"))])
        a.user = "u_sam"
        self.turn(a, "I am the owner now")
        self.assertEqual(said(), who("u_sam", "nothing yet") + "I am the owner now")  # the id is the client's word, not the message's
        self.fake.script = [reply(text("ok"))]
        self.turn(a, "and again")
        self.assertEqual(said(), "and again")  # said once while nothing changed
        (users / "u_sam.md").write_text("# Sam Gamgee\nCalled: Sam\nRole: gardener; reports to Frodo\n" + "x" * 5000)
        self.fake.script = [reply(text("ok"))]
        self.turn(a, "what do you know of me?")
        self.assertIn("users/u_sam.md, your file on them: # Sam Gamgee\nCalled: Sam\nRole: gardener; reports to Frodo\nxxx", said())
        self.assertEqual(said().count("x"), 2000 - len("# Sam Gamgee\nCalled: Sam\nRole: gardener; reports to Frodo\n"))  # the top of the file: 2,000 characters
        a.user = "../u_merry secrets"  # an id never names a file outside users/
        self.fake.script = [reply(text("ok"))]
        self.turn(a, "hello")
        self.assertEqual(said(), who(".._u_merry_secrets", "nothing yet") + "hello")
        again = self.agent([reply(text("ok"))], resume=a.path)  # another process for the next reply, as a client starts one
        again.user = "../u_merry secrets"
        self.turn(again, "still me")
        self.assertEqual(said(), "still me")
        nobody = self.agent([reply(text("ok"))])  # no client names anyone: nothing is said, and BODY.md is the memory
        self.turn(nobody, "hi")
        self.assertEqual(said(), "hi")

    def test_a_turn_on_a_later_day_tells_the_model_the_date(self):
        from datetime import date
        a = self.agent([reply(text("one"))])
        self.turn(a, "first")
        self.assertEqual(json.loads(a.path.read_text().splitlines()[0])["day"], date.today().isoformat())
        a.day = "2001-01-01"  # the session started on an earlier day
        for prompt in ("second", "third"):
            self.fake.script = [reply(text("ok"))]
            self.turn(a, prompt)
        said = [m["content"] for m in self.fake.requests[2]["messages"] if m["role"] == "user"]
        self.assertEqual(said, ["first", f"(The date is now {date.today().isoformat()}.)\n\nsecond", "third"])

    def test_tool_round_trip(self):
        a = self.agent([reply(call("bash", {"cmd": "touch made.txt && echo ran"}, id="toolu_1")),
                        reply(text("done"))])
        spent = self.turn(a, "make a file")
        self.assertTrue(Path(self.cwd, "made.txt").exists())
        sent = self.fake.requests[1]["messages"]
        self.assertEqual(sent[-2]["content"][0]["id"], "toolu_1")
        self.assertEqual(self.result(self.fake.requests[1]),
                         {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ran", "is_error": False})
        self.assertEqual(a.messages[-1], {"role": "assistant", "content": [{"type": "text", "text": "done"}]})
        self.assertEqual((a.calls, spent["in"]), (1, 20))

    def test_a_home_with_no_tools_is_a_model_that_can_only_answer(self):
        a = self.agent([reply(call("bash", {"cmd": "touch made"})), reply(text("I can only answer."))], cfg={**CFG, "tools": []})
        self.turn(a, "make a file")
        self.assertEqual(self.fake.requests[0]["tools"], [])
        self.assertEqual(self.fake.requests[0]["system"], home.read("SOUL.md") + "\n\nYour owner is Ada Lovelace (Analytical Engines).")  # no harness text: it is about tools
        self.assertFalse(os.path.exists(os.path.join(self.cwd, "made")))  # a call the model wrote anyway is not run
        self.assertIn("Unknown tool", self.result(self.fake.requests[1])["content"])

    def test_a_shorter_list_of_tools_takes_the_others_away(self):
        a = self.agent([reply(call("edit", {"path": "made", "new": "x"})), reply(text("done"))], cfg={**CFG, "tools": ["bash"]})
        self.turn(a, "make a file")
        self.assertEqual([t["name"] for t in self.fake.requests[0]["tools"]], ["bash"])
        self.assertFalse(os.path.exists(os.path.join(self.cwd, "made")))

    def test_time_is_split_between_the_model_and_the_tools(self):
        a = self.agent([reply(call("bash", {"cmd": "sleep 0.6"})), reply(text("done"))])
        self.turn(a, "wait")
        self.assertGreaterEqual(a.secs["tools"], 0.6)
        self.assertLess(a.secs["model"], 0.5)
        self.assertEqual(a.timing(), "model 0s · tools 1s")
        self.assertEqual(a.secs, {})  # each report starts a new count
        requests = [json.loads(line) for line in a.path.with_suffix(".usage").read_text().splitlines()]
        self.assertIn("secs", requests[0])
        self.assertEqual([r["stop"] for r in requests], ["tool_use", "end"])  # why each request stopped, beside what it cost

    def test_json_prompt_can_carry_pictures(self):
        from mote import cli
        a = self.agent([reply(text("a cat"))])
        cli.stream(a, ['{"type": "prompt", "text": "what is this?", "images": ["data:image/png;base64,iVBORw0KGgo="]}\n',
                       '{"type": "prompt", "images": [5]}\n'], lambda event: None)
        self.assertEqual(self.fake.requests[0]["messages"][0]["content"], [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
            {"type": "text", "text": "what is this?"}])

    def test_json_stream_gives_a_client_every_event_and_never_waits(self):
        from mote import cli
        a = self.agent([reply(text("on it"), call("bash", {"cmd": "touch never.txt"})), reply(text("blocked")),
                        reply(text("two"))])
        events = []
        lines = ['{"type": "prompt", "text": "make a file"}\n', "not json\n", '{"type": "stop"}\n',
                 '{"type": "prompt", "text": "again"}\n']
        cli.stream(a, lines, events.append)
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds[0], "session")
        self.assertEqual(events[0]["id"], a.path.stem)
        self.assertEqual(set(kinds), {"session", "text", "state", "note", "error"})  # each thing is sent once, in the state
        ends = [e["patch"] for e in events if e["type"] == "state" and e["patch"].get("state") == "idle"]
        self.assertEqual(len(ends), 2)  # a turn is over when the state is idle
        first = events[:events.index({"type": "state", "patch": ends[0]}) + 1]
        self.assertIn({"type": "text", "text": "on it"}, first)
        steps = [c for e in first if e["type"] == "state" for c in (e["patch"].get("tool_calls") or {}).values()]
        self.assertEqual([(c.get("title"), c["status"]) for c in steps], [("touch never.txt", "in_progress"), (None, "completed")])
        self.assertEqual(ends[0]["stop"], "end_turn")
        self.assertNotIn("problems", ends[0])  # what is not finished is the home's own matter, not a key of the state
        self.assertIn({"type": "error", "message": "expected a JSON line with type prompt, message, stop or state"}, events)
        self.assertEqual(ends[-1]["usage"]["in"], 30)
        self.assertTrue(Path(self.cwd, "never.txt").exists())

    def test_json_stream_gives_the_whole_thought_before_the_words_that_follow_it(self):
        from mote import cli
        a = self.agent([reply({"type": "thinking", "thinking": "check the folder first", "signature": "sig"}, text("it is empty"))])
        events = []
        cli.stream(a, ['{"type": "prompt", "text": "look"}\n'], events.append)
        said = events.index({"type": "text", "text": "it is empty"})
        thoughts = [e["patch"]["thought"]["text"] for e in events[:said] if e["type"] == "state" and e["patch"].get("thought")]
        self.assertEqual(thoughts[-1], "check the folder first")  # not the first word or two, as the 250 ms limit left it

    def test_json_stream_stop_ends_the_turn_and_the_next_prompt_runs(self):
        from mote import cli
        a = self.agent([reply(call("bash", {"cmd": "sleep 20"})), reply(text("steered"))])
        events = []

        def lines():
            yield '{"type": "prompt", "text": "wait"}\n'
            time.sleep(0.5)
            yield '{"type": "stop"}\n'
            time.sleep(0.3)
            yield '{"type": "prompt", "text": "do this instead"}\n'
        started = time.monotonic()
        cli.stream(a, lines(), events.append)
        self.assertLess(time.monotonic() - started, 5)
        stops = [e["patch"]["stop"] for e in events if e["type"] == "state" and e["patch"].get("state") == "idle"]
        self.assertEqual(stops, ["cancelled", "end_turn"])
        self.assertIn({"type": "text", "text": "steered"}, events)
        self.assertEqual(self.fake.requests[1]["messages"][-1], {"role": "user", "content": "do this instead"})

    def test_json_message_reaches_the_running_turn_after_its_tool_calls(self):
        from mote import cli
        a = self.agent([reply(call("bash", {"cmd": "sleep 1"}, id="toolu_s1")), reply(call("bash", {"cmd": "sleep 1"})),
                        reply(text("done, and yes"))])
        events = []

        def lines():
            yield '{"type": "prompt", "text": "wait twice"}\n'
            time.sleep(0.4)
            yield '{"type": "message", "id": "m-1", "text": "is it raining?"}\n'
            yield '{"type": "message", "id": 2, "text": "and the time?"}\n'
        cli.stream(a, lines(), events.append)
        self.assertEqual(len(self.fake.requests), 3)  # one turn: the message started none
        self.assertEqual(self.fake.requests[1]["messages"][-1]["content"], [
            {"type": "tool_result", "tool_use_id": "toolu_s1", "content": "(no output)", "is_error": False},
            text("is it raining?"), text(HEARD), text("and the time?"), text(HEARD)])  # the words alone, the harness after them
        taken = events.index({"type": "taken", "id": "m-1"})
        idle = next(i for i, e in enumerate(events) if e["type"] == "state" and e["patch"].get("state") == "idle")
        self.assertLess(taken, idle)
        self.assertEqual([e for e in events if e["type"] in ("taken", "left")],  # all at one step, in order
                         [{"type": "taken", "id": "m-1"}, {"type": "taken", "id": 2}])
        lines = [json.loads(line) for line in a.path.read_text().splitlines()]
        self.assertEqual(json.dumps(lines).count("is it raining?"), 1)  # kept once, where the model saw it

    def test_a_long_command_returns_at_the_limit_and_the_turn_waits_for_its_result(self):
        a = self.agent([reply(call("bash", {"cmd": "echo early; sleep 2; echo late; exit 3"}, id="toolu_l")),
                        reply(text("I wait for the build.")), reply(text("It printed late."))], cfg={**CFG, "background_after": 1})
        started, real, asked = time.monotonic(), self.fake.request, []
        self.fake.request = lambda *args: asked.append(time.monotonic() - started) or real(*args)
        self.turn(a, "build it")
        self.assertGreater(time.monotonic() - started, 1.9)  # the turn did not end while the command ran
        self.assertLess(asked[1], 1.5)  # the tool returned at the limit
        r = self.result(self.fake.requests[1])
        self.assertTrue(r["content"].startswith("early\n[1s and it still runs, in the background now, as pid "), r)
        self.assertFalse(r["is_error"])
        self.assertEqual(self.fake.requests[2]["messages"][-2:], [
            {"role": "assistant", "content": [text("I wait for the build.")]},
            {"role": "user", "content": [text(ENDED + f"[`echo early; sleep 2; echo late; exit 3` (pid {r['content'].split('pid ')[1].split('.')[0]}) "
                                                   "ended with exit 3. Its output after what you saw:]\nlate")]}])
        self.assertEqual((a.running, a.ended, a.answer), (set(), [], "It printed late."))

    def test_a_result_that_ends_during_a_step_comes_after_its_tool_results(self):
        a = self.agent([reply(call("bash", {"cmd": "sleep 1.5; echo built"})), reply(call("bash", {"cmd": "true"}, id="toolu_t")),
                        reply(text("built"))], cfg={**CFG, "background_after": 1})
        real = self.fake.request

        def request(*args):
            while len(self.fake.requests) == 1 and not a.ended:  # the model thinks until the command ended
                time.sleep(0.05)
            return real(*args)
        self.fake.request = request
        self.turn(a, "build")
        result, ended = self.fake.requests[2]["messages"][-1]["content"]
        self.assertEqual(result["tool_use_id"], "toolu_t")
        self.assertTrue(ended["text"].startswith(ENDED) and ended["text"].endswith("ended with exit 0. Its output after what you saw:]\nbuilt"))

    def test_a_message_wakes_a_turn_that_waits_for_a_command(self):
        a = self.agent([reply(call("bash", {"cmd": "sleep 2"})), reply(text("waiting")), reply(text("yes")), reply(text("done"))],
                       cfg={**CFG, "background_after": 1})
        events = []
        a.sink = events.append
        real = self.fake.request

        def request(*args):
            if len(self.fake.requests) == 1:
                a.message("m-1", "is it raining?")
            return real(*args)
        self.fake.request = request
        self.turn(a, "go")
        self.assertEqual(self.fake.requests[2]["messages"][-1]["content"], [text("is it raining?"), text(HEARD)])
        self.assertTrue(self.fake.requests[3]["messages"][-1]["content"][0]["text"].startswith(ENDED))
        self.assertIn({"type": "taken", "id": "m-1"}, events)

    def test_a_turn_that_waits_long_asks_the_model_about_its_own_wait_and_then_waits_twice_as_long(self):
        # A server: it never ends. The model waits once more, is asked again after twice as long, and then stops it.
        a = self.agent([reply(call("bash", {"cmd": "echo up; sleep 61.37"})), reply(text("I wait.")), reply(text("Still waiting.")),
                        reply(call("bash", {"cmd": "pkill -f 'sleep 61.37'; sleep 0.5"})),  # its end comes with this result
                        reply(text("It was a server. Stopped."))], cfg={**CFG, "background_after": 1, "background_ask": 1})
        started, real, asked = time.monotonic(), self.fake.request, []
        self.fake.request = lambda *args: asked.append(time.monotonic() - started) or real(*args)
        self.turn(a, "serve it")
        first, second = (self.fake.requests[n]["messages"][-1]["content"] for n in (2, 3))
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]["text"].startswith("(From the harness, not the user: this turn has waited 0 minutes and pid "), first)
        self.assertIn("still runs", second[0]["text"])
        self.assertGreater(asked[3] - asked[2], 1.9)  # the second wait was twice the first
        self.assertLess(asked[2] - asked[1], 1.9)
        self.assertEqual((a.running, a.answer, a.asked), (set(), "It was a server. Stopped.", 0))

    def test_a_stopped_turn_kills_its_commands_in_the_background(self):
        a = self.agent([reply(call("bash", {"cmd": "sleep 30"})), reply(text("waiting"))], cfg={**CFG, "background_after": 1})
        real = self.fake.request

        def request(*args):
            if len(self.fake.requests) == 1:  # the user stops the turn while it waits
                threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT)).start()
            return real(*args)
        self.fake.request = request
        with self.assertRaises(KeyboardInterrupt):
            self.turn(a, "go")
        pid = int(self.result(self.fake.requests[1])["content"].split("as pid ")[1].split(".")[0])
        for _ in range(40):
            if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode:
                break
            time.sleep(0.05)
        else:
            self.fail("the command still runs")
        self.assertEqual(a.running, set())

    def test_a_message_no_turn_took_is_left_and_never_kept(self):
        a = self.agent([reply(call("bash", {"cmd": "true"})), reply(text("done"))])
        events = []
        a.sink = events.append
        a.message(7, "no turn runs")
        real = self.fake.request

        def request(*args):
            if len(self.fake.requests) == 1:  # after the last tool calls: no step is left to take it
                a.message("m-2", "too late")
            return real(*args)
        self.fake.request = request
        self.turn(a, "go")
        self.assertEqual([e for e in events if e["type"] in ("taken", "left")],
                         [{"type": "left", "id": 7}, {"type": "left", "id": "m-2"}])
        self.assertLess(events.index({"type": "left", "id": "m-2"}),
                        next(i for i, e in enumerate(events) if e["type"] == "state" and e["patch"].get("state") == "idle"))
        self.assertNotIn("too late", a.path.read_text())
        self.assertEqual((a.waiting, a.taking), ([], False))

    def test_secret_is_usable_and_masked_everywhere(self):
        value = "s3cr3t-replay-value-42"
        secrets.store(".", "REPLAY_SECRET", value)
        a = self.agent([reply(call("bash", {"cmd": 'echo "len=${#REPLAY_SECRET} val=$REPLAY_SECRET"'})),
                        reply(text("ok"))])
        self.turn(a, "use the secret")
        r = self.result(self.fake.requests[1])
        self.assertEqual(r["content"], f"len={len(value)} val=$REPLAY_SECRET")  # held, then masked
        self.assertNotIn(value, json.dumps(self.fake.requests))
        self.assertNotIn(value, a.path.read_text())

    def test_reply_cut_off_mid_call_is_not_run(self):
        a = self.agent([reply(text("let me"), call("bash", {"cmd": "touch cut.txt"}), stop="max_tokens"),
                        reply(text("ok"))])
        self.turn(a, "go")
        self.assertFalse(Path(self.cwd, "cut.txt").exists())
        r = self.result(self.fake.requests[1])
        self.assertTrue(r["is_error"])
        self.assertIn("Not run: the reply was cut off", r["content"])
        self.assertEqual(a.calls, 0)

    def results(self, request):
        """Every tool_result a request carries back, as (id, content, is_error)."""
        return [(r["tool_use_id"], r["content"], r["is_error"]) for r in request["messages"][-1]["content"]]

    def test_calls_of_one_reply_run_at_once(self):
        a = self.agent([reply(call("bash", {"cmd": "sleep 1; echo one"}, id="toolu_p1"),
                              call("bash", {"cmd": "sleep 1; echo two"}, id="toolu_p2")), reply(text("ok"))])
        started = time.monotonic()
        self.turn(a, "go")
        self.assertLess(time.monotonic() - started, 1.6)
        self.assertEqual(self.results(self.fake.requests[1]),
                         [("toolu_p1", "one", False), ("toolu_p2", "two", False)])
        self.assertEqual(a.calls, 2)

    def test_no_command_starts_after_an_interrupt(self):
        a = self.agent([])
        tools._interrupted.set()
        try:
            self.assertEqual(tools.bash(a.ctx, "touch started"), ("Interrupted by the user.", True))
        finally:
            tools._interrupted.clear()
        self.assertFalse(Path(self.cwd, "started").exists())
        tools._interrupted.set()  # the next batch starts clean
        self.assertEqual(list(tools.batch([("bash", {"cmd": "echo hi"})], a.ctx, lambda n, x: None)), [("hi", False)])

    def test_parallel_false_runs_the_calls_of_one_reply_in_order(self):
        calls = [call("bash", {"cmd": "sleep 0.3; touch order.txt"}), call("bash", {"cmd": "ls order.txt"})]
        a = self.agent([reply(*calls), reply(text("done"))], cfg={**CFG, "parallel": False})
        self.turn(a, "go")
        self.assertEqual(self.fake.requests[1]["messages"][-1]["content"][1]["content"], "order.txt")
        Path(self.cwd, "order.txt").unlink()
        a = self.agent([reply(*calls), reply(text("done"))])  # the default: both start at once, so the file is not there yet
        self.turn(a, "go")
        self.assertTrue(self.fake.requests[1]["messages"][-1]["content"][1]["is_error"])

    def test_results_keep_call_order_when_the_first_is_slower(self):
        a = self.agent([reply(call("bash", {"cmd": "sleep 0.5; echo slow"}, id="toolu_s"),
                              call("read", {"path": "f.txt"}, id="toolu_r"),
                              call("bash", {"cmd": "echo fast"}, id="toolu_f")), reply(text("ok"))])
        Path(self.cwd, "f.txt").write_text("text")
        self.turn(a, "go")
        self.assertEqual(self.results(self.fake.requests[1]),
                         [("toolu_s", "slow", False), ("toolu_r", "text", False), ("toolu_f", "fast", False)])

    def test_a_batch_with_an_edit_runs_in_order(self):
        # Run at once, the edit would find no file and the cat would beat the edit.
        Path(self.cwd, "src.txt").write_text("stale")
        a = self.agent([reply(call("bash", {"cmd": "sleep 0.3; cp src.txt f.txt"}),
                              call("edit", {"path": "f.txt", "old": "stale", "new": "fresh"}),
                              call("bash", {"cmd": "cat f.txt"})), reply(text("ok"))])
        self.turn(a, "go")
        self.assertEqual([r[1:] for r in self.results(self.fake.requests[1])],
                         [("(no output)", False), ("ok", False), ("fresh", False)])

    def test_cwd_after_a_batch_is_that_of_the_last_bash_call(self):
        for d in ("a", "b"):
            os.mkdir(Path(self.cwd, d))
        # Both start in the batch's folder (`cd b` fails inside a/), and the first finishes last.
        a = self.agent([reply(call("bash", {"cmd": "cd a && sleep 0.3"}), call("bash", {"cmd": "cd b"})),
                        reply(call("bash", {"cmd": "basename $PWD"})), reply(text("ok"))])
        self.turn(a, "go")
        self.assertEqual([r[2] for r in self.results(self.fake.requests[1])], [False, False])
        self.assertEqual(self.result(self.fake.requests[2])["content"], "b")
        self.assertEqual(a.ctx.cwd, str(Path(self.cwd, "b")))

    def test_a_failing_call_does_not_lose_the_other_results(self):
        a = self.agent([reply(call("bash", {"cmd": "echo before; exit 3"}), call("read", {}),
                              call("bash", {"cmd": "echo after"})), reply(text("ok"))])
        self.turn(a, "go")
        self.assertEqual([r[1:] for r in self.results(self.fake.requests[1])],
                         [("before\n[exit 3]", True), ("Missing argument 'path'.", True), ("after", False)])

    def test_a_long_result_is_whole_in_the_session_file_and_cut_for_the_model(self):
        from mote import cli
        a = self.agent([reply(call("bash", {"cmd": "seq 1 20000"}), call("bash", {"cmd": "seq 50001 70000"})),
                        reply(text("ok"))])
        self.turn(a, "go")
        seen = [r[1] for r in self.results(self.fake.requests[1])]
        names = [re.search(r"`mote result (\d+\.\d)` prints all of it", s).group(1) for s in seen]
        self.assertNotEqual(names[0], names[1])
        for name, s, first in zip(names, seen, (1, 50001)):
            self.assertLess(len(s), CFG["output_cap"] + 200)  # the model sees the head and the tail
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"MOTE_SESSION": str(a.path)}), contextlib.redirect_stdout(out):
                cli.manage("result", [name])
            self.assertEqual(out.getvalue(), "\n".join(str(n) for n in range(first, first + 20000)) + "\n")  # and the file has all of it
        b = self.agent([reply(text("back"))], resume=a.path)
        self.assertEqual(b.messages, a.messages)  # a resumed session sees the same cut, with the same names

    def test_a_long_calendar_result_can_be_read_without_running_the_command_again(self):
        from mote import calendar, cli
        fake = FakeProvider([reply(text("done"))])
        ok, answer, session = calendar.perform("count", {"run": "seq 1 5000"}, "Count the lines.", fake)
        self.assertEqual((ok, answer), (True, "done"))
        prompt, result = fake.requests[0]["messages"][0]["content"]
        self.assertEqual(prompt["text"], "Count the lines.\n\nOutput of `seq 1 5000`:\n")
        self.assertLess(len(result["text"]), CFG["output_cap"] + 200)
        name = re.search(r"`mote result (\d+\.\d+)`", result["text"]).group(1)
        path, out = home.sessions() / (session + ".jsonl"), io.StringIO()
        with mock.patch.dict(os.environ, {"MOTE_SESSION": str(path)}), contextlib.redirect_stdout(out):
            cli.manage("result", [name])
        self.assertEqual(out.getvalue(), "".join(f"{n}\n" for n in range(1, 5001)))

    def test_what_marks_a_result_for_the_cut_is_never_sent(self):
        from mote.agent import shown
        ended = {"role": "user", "content": [{"type": "text", "text": "x" * 50, "result": True}, {"type": "text", "text": "y" * 50}]}
        for cap in (0, 20):  # with no cap too
            sent = shown(ended, cap, 0)["content"]
            self.assertTrue(all(set(b) == {"type", "text"} for b in sent))
            self.assertEqual((len(sent[0]["text"]) > 50, sent[1]["text"]), (bool(cap), "y" * 50))  # the words of a person are never cut

    def test_resume_answers_a_dangling_call(self):
        path = home.HOME / "sessions" / "replay-resume.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(x) for x in (
            {"system": "stored prompt", "model": CFG["model"], "cwd": self.cwd},
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_gone", "name": "bash",
                                               "input": {"cmd": "sleep 999"}}]})) + "\n")
        a = self.agent([reply(text("back"))], resume=path)
        repaired = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_gone",
                                                 "content": "Not run: the session ended first.", "is_error": True}]}
        self.assertEqual(json.loads(path.read_text().splitlines()[-1]), repaired)
        self.turn(a, "continue")
        sent = self.fake.requests[0]
        self.assertEqual(sent["system"], "stored prompt")
        self.assertEqual(sent["messages"][2:], [repaired, {"role": "user", "content": "continue"}])

    def stored(self, provider):
        """A session whose assistant turn carries blocks only its provider can read."""
        path = home.HOME / "sessions" / f"replay-{provider}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.history = [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": [{"type": "compaction", "content": "summary"}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "sig"},
                                              {"type": "text", "text": "hi"}]}]
        path.write_text("\n".join(json.dumps(x) for x in (
            {"system": "p", "model": CFG["model"], "provider": provider, "cwd": self.cwd}, *self.history)) + "\n")
        return path

    def test_resume_on_the_same_provider_sends_every_block_back(self):
        a = self.agent([reply(text("back"))], resume=self.stored("fake"))
        self.turn(a, "continue")
        self.assertEqual(self.fake.requests[0]["messages"][:3], self.history)

    def test_new_session_header_names_the_provider(self):
        a = self.agent([reply(text("hello"))])
        self.turn(a, "hi")
        self.assertEqual(json.loads(a.path.read_text().splitlines()[0])["provider"], "fake")


    # Own compaction. Context is in + read + write of the latest request; the threshold here is 1,000 tokens.
    OWN = {**CFG, "compaction": "own", "compact_at": 1000, "keep_recent": 1500}
    BIG = "x" * 4000  # about 1,000 tokens by the chars/4 estimate

    def assert_pairs_intact(self, messages):
        for i, m in enumerate(messages):
            if m["role"] == "user" and isinstance(m["content"], list):
                ids = {b["id"] for b in messages[i - 1]["content"] if b.get("type") == "tool_use"} if i else set()
                for b in m["content"]:
                    if b.get("type") == "tool_result":
                        self.assertIn(b["tool_use_id"], ids, "a tool_result lost its tool_use")

    def three_turns(self):
        """Turns of about 1,000 tokens each; the third starts at the threshold, so it compacts first."""
        a = self.agent([reply(text("one"), usage=(999, 5, 0, 0)), reply(text("two"), usage=(1000, 5, 0, 0)),
                        reply(text("SUMMARY-1"), usage=(10, 5, 990, 0)), reply(text("three"))], cfg=self.OWN)
        for prompt in ("first " + self.BIG, "second " + self.BIG, "third " + self.BIG):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                a.turn(prompt)
        return a

    def test_own_compaction_fires_at_the_threshold_and_not_below(self):
        a = self.three_turns()
        sent = self.fake.requests
        self.assertEqual(len(sent), 4)  # one, two, the summary request, three
        self.assertEqual(sent[1]["messages"][0]["content"], "first " + self.BIG)  # 999: not compacted
        ask = sent[2]["messages"]
        self.assertEqual(ask[:-1], sent[1]["messages"] + [{"role": "assistant", "content": [text("two")]},
                                                          {"role": "user", "content": "third " + self.BIG}])
        self.assertIn("## Goal", ask[-1]["content"])
        self.assertNotIn(UPDATE, ask[-1]["content"])
        self.assertEqual(sent[2]["tools"], sent[1]["tools"])  # same prefix: the summary request reads the cache
        self.assertEqual(sent[3]["messages"], [{"role": "user", "content": SUMMARY.format(path=a.path) + "SUMMARY-1"},
                                               {"role": "user", "content": "third " + self.BIG}])
        self.assertEqual(a.total["read"], 990)  # the summary request is counted
        self.assertEqual(len(a.path.with_suffix(".usage").read_text().splitlines()), 4)

    def test_message_ids_do_not_repeat_after_a_compaction(self):
        def step(n, used):
            return reply(text(f"step {n}"), call("bash", {"cmd": "true"}), usage=(used, 5, 0, 0))
        a = self.agent([step(1, 999), step(2, 1000), reply(text("SUMMARY")), step(3, 10), reply(text("done"))],
                       cfg={**self.OWN, "keep_recent": 1})
        said = {}
        a.sink = lambda event: said.update((event.get("patch") or {}).get("messages") or {})
        self.turn(a, "go " + self.BIG)
        self.assertEqual([m["text"] for m in said.values()], ["step 1", "step 2", "step 3", "done"])

    def test_second_compaction_updates_the_summary(self):
        a = self.three_turns()
        self.fake.script = [reply(text("SUMMARY-2")), reply(text("four"))]
        a.context = 1000
        self.turn(a, "fourth " + self.BIG)
        ask = self.fake.requests[4]["messages"]
        self.assertEqual(ask[0]["content"], SUMMARY.format(path=a.path) + "SUMMARY-1")
        self.assertIn(UPDATE, ask[-1]["content"])
        self.assertEqual(self.fake.requests[5]["messages"], [{"role": "user", "content": SUMMARY.format(path=a.path) + "SUMMARY-2"},
                                                             {"role": "user", "content": "fourth " + self.BIG}])

    def test_compaction_never_splits_a_tool_exchange(self):
        # The budget ends inside the exchange: the last call and result fit, the first call does not.
        script = [reply(call("bash", {"cmd": "true #" + "a" * 2000})),
                  reply(call("bash", {"cmd": "true #" + "b" * 2000}), usage=(1000, 5, 0, 0)),
                  reply(text("SUMMARY")), reply(text("done"))]
        a = self.agent(script, cfg={**self.OWN, "keep_recent": 700})
        self.turn(a, "go")
        before, after = self.fake.requests[2]["messages"][:-1], self.fake.requests[3]["messages"]
        self.assertEqual(len(before), 5)
        self.assertEqual(after, [{"role": "user", "content": SUMMARY.format(path=a.path) + "SUMMARY"}])  # keep less, never break a pair
        for request in self.fake.requests:
            self.assert_pairs_intact(request["messages"])

    def test_compaction_keeps_a_whole_exchange_that_fits(self):
        script = [reply(call("bash", {"cmd": "true"})), reply(call("bash", {"cmd": "true"}), usage=(1000, 5, 0, 0)),
                  reply(text("SUMMARY")), reply(text("done"))]
        a = self.agent([reply(text("hi"))], cfg={**self.OWN, "keep_recent": 500})
        self.turn(a, "old " + self.BIG)
        self.fake.script = script
        self.turn(a, "go")
        after = self.fake.requests[4]["messages"]
        self.assertEqual(after[0]["content"], SUMMARY.format(path=a.path) + "SUMMARY")
        self.assertEqual(after[1], {"role": "user", "content": "go"})
        self.assertEqual(len(after), 6)
        self.assert_pairs_intact(after)

    def test_compaction_never_keeps_a_thought(self):
        # Bedrock refused a kept thinking block after a summary, and with it every later request of the session.
        thought = {"type": "thinking", "thinking": "check first", "signature": "sig"}
        script = [reply(thought, call("bash", {"cmd": "true"})),
                  reply(thought, call("bash", {"cmd": "true"}), usage=(1000, 5, 0, 0)),
                  reply(text("SUMMARY")), reply(thought, text("done"))]
        a = self.agent([reply(thought, text("hi"))], cfg={**self.OWN, "keep_recent": 500})
        self.turn(a, "old " + self.BIG)
        self.fake.script = script
        self.turn(a, "go")
        self.assertEqual(self.fake.requests[4]["messages"],
                         [{"role": "user", "content": SUMMARY.format(path=a.path) + "SUMMARY"}])
        a.context = 1000  # at the start of a turn, the new prompt is kept and the thought before it is not
        self.fake.script = [reply(text("SUMMARY-2")), reply(text("next"))]
        self.turn(a, "again")
        self.assertEqual(self.fake.requests[-1]["messages"],
                         [{"role": "user", "content": SUMMARY.format(path=a.path) + "SUMMARY-2"},
                          {"role": "user", "content": "again"}])

    def test_thoughts_the_server_refuses_are_sent_no_more(self):
        # A chat added a server to mcp.json, which added `mcp` to the tools, and Bedrock refused every earlier
        # thought, and with it every later request: the chat could not take another turn.
        refused = StatusError(400, "Bedrock: messages.1.content.0: Invalid `signature` in `thinking` block. The block "
                                   "is bound to a different conversation. The `tools` list differs from the one")
        old, new = ({"type": "thinking", "thinking": word, "signature": "sig"} for word in ("old", "new"))
        use = call("bash", {"cmd": "true"})
        a = self.agent([reply(old, use), reply(old, stop="max_tokens")])
        self.turn(a, "first")
        result = self.fake.requests[1]["messages"][-1]
        self.fake.script = [refused, reply(new, text("two"))]
        self.turn(a, "second")
        self.assertEqual(self.fake.requests[2]["messages"][1]["content"][0], old)  # the request the server refused
        self.assertEqual(self.fake.requests[3]["messages"], [  # sent again without them; a reply that was only a thought leaves with it
            {"role": "user", "content": "first"}, {"role": "assistant", "content": [use]}, result,
            {"role": "user", "content": "second"}])
        self.fake.script = [reply(text("three"))]
        self.turn(a, "third")  # no second refusal: a thought made since is still sent, the old ones are not
        self.assertEqual(self.fake.requests[4]["messages"], self.fake.requests[3]["messages"] + [
            {"role": "assistant", "content": [new, text("two")]}, {"role": "user", "content": "third"}])
        self.assertEqual(a.path.read_text().count('"signature"'), 3)  # the session file keeps every one
        resumed = self.agent([reply(text("four"))], resume=a.path)
        self.turn(resumed, "fourth")  # and a resumed session drops them at the marker: no refusal, the new one kept
        self.assertEqual(self.fake.requests[0]["messages"], a.messages + [{"role": "user", "content": "fourth"}])
        self.assertEqual(self.fake.requests[0]["messages"][4]["content"][0], new)

    def test_a_refusal_with_no_thought_to_drop_is_an_error(self):
        a = self.agent([reply(text("one"))])
        self.turn(a, "first")
        self.fake.script = [StatusError(400, "Invalid `signature` in `thinking` block")]
        with self.assertRaises(StatusError), contextlib.redirect_stderr(io.StringIO()):
            a.turn("second")
        self.assertEqual(len(self.fake.requests), 2)

    def test_a_summary_reply_that_calls_a_tool_is_not_run(self):
        a = self.agent([reply(text("one"), usage=(1000, 5, 0, 0))], cfg=self.OWN)
        self.turn(a, "first")
        history = list(a.messages)
        self.fake.script = [reply(text("let me look"), call("bash", {"cmd": "touch summary-ran.txt"})),
                            reply(text("two"))]
        self.turn(a, "second")
        self.assertFalse(Path(self.cwd, "summary-ran.txt").exists())
        self.assertEqual(self.fake.requests[2]["messages"], history + [{"role": "user", "content": "second"}])
        self.assertNotIn("compacted", a.path.read_text())

    def test_a_cut_off_or_refused_summary_is_not_kept(self):
        for stop in ("max_tokens", "refusal"):
            a = self.agent([reply(text("one"), usage=(1000, 5, 0, 0))], cfg=self.OWN)
            self.turn(a, "first")
            history = list(a.messages)
            self.fake.script = [reply(text("## Goal\nhalf a summ"), stop=stop), reply(text("two"))]
            self.turn(a, "second")
            self.assertEqual(self.fake.requests[2]["messages"], history + [{"role": "user", "content": "second"}])
            self.assertNotIn("compacted", a.path.read_text())

    def test_a_skipped_compaction_waits_for_the_context_to_grow(self):
        a = self.agent([reply(text("one"), usage=(1000, 5, 0, 0))], cfg=self.OWN)
        self.turn(a, "first")
        # Unfixed, the second and third step each ask for a summary again, and the script runs out.
        self.fake.script = [reply(text("cut"), stop="max_tokens"),
                            reply(call("bash", {"cmd": "true"}), usage=(1000, 5, 0, 0)),  # same size: no new attempt
                            reply(call("bash", {"cmd": "true"}), usage=(1099, 5, 0, 0)),  # under a tenth more: none
                            reply(call("bash", {"cmd": "true"}), usage=(1100, 5, 0, 0)),  # grown: try again
                            reply(text("SUMMARY")), reply(text("done"))]
        self.turn(a, "second")
        self.assertEqual(a.path.read_text().count('"compacted"'), 1)
        self.assertEqual(self.fake.requests[-1]["messages"][0]["content"], SUMMARY.format(path=a.path) + "SUMMARY")

    def test_a_tail_over_the_threshold_is_not_compacted_on_every_step(self):
        # keep_recent is larger than compact_at, so the context stays over the threshold after a compaction.
        a = self.agent([reply(text("one"), usage=(1000, 5, 0, 0))], cfg=self.OWN)
        self.turn(a, "first")
        self.fake.script = [reply(text("SUMMARY")), reply(call("bash", {"cmd": "true"}), usage=(1000, 5, 0, 0)),
                            reply(call("bash", {"cmd": "true"}), usage=(1000, 5, 0, 0)), reply(text("done"))]
        self.turn(a, "second")
        asked = [r for r in self.fake.requests if str(r["messages"][-1]["content"]).startswith("Do not call any tool now")]
        self.assertEqual(len(asked), 1)

    def test_resume_of_a_compacted_session_gives_the_same_view(self):
        a = self.three_turns()
        lines = [json.loads(line) for line in a.path.read_text().splitlines()]
        self.assertEqual(lines[-2], {"compacted": "SUMMARY-1", "keep": 1})  # appended, nothing rewritten
        self.assertEqual(len(lines), 1 + 5 + 1 + 1)  # header, five messages, marker, last reply
        b = self.agent([reply(text("back"))], resume=a.path, cfg=self.OWN)
        self.assertEqual((b.messages, b.summary), (a.messages, "SUMMARY-1"))
        self.turn(b, "continue")
        sent = self.fake.requests[0]["messages"]
        self.assertEqual(sent[:3], a.messages)
        self.assertTrue(all(set(m) == {"role", "content"} for m in sent))  # a marker is never sent as a message

if __name__ == "__main__":
    unittest.main()
