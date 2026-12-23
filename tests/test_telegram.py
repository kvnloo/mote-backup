"""The Telegram plugin, offline: a local server stands in for the Bot API and a script for `mote --json`.

It checks what a person would notice: an allowed user gets the answer in their chat, anybody else gets nothing,
`/new` drops the session, a long answer arrives in pieces, and `mote <plugin>` runs a file that config.json names.
"""
import http.server
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "telegram" / "telegram.py"

STUB = '''#!/usr/bin/env {python}
import json, sys
resumed = "--session" in sys.argv
print(json.dumps({{"type": "session", "id": "20261202-120000-abcd"}}), flush=True)
for line in sys.stdin:
    event = json.loads(line)
    if event.get("type") == "message":
        print(json.dumps({{"type": "left", "id": event["id"]}}), flush=True)
        continue
    if event.get("type") != "prompt":
        continue
    said = ("again: " if resumed else "") + "you said " + event["text"]
    if event["text"] == "long":
        said = "\\n".join("line %d" % n for n in range(1200))
    print(json.dumps({{"type": "text", "text": said}}), flush=True)
    print(json.dumps({{"type": "state", "patch": {{"messages": {{"msg-2": {{"text": said}}}}}}}}), flush=True)
    print(json.dumps({{"type": "state", "patch": {{"state": "idle", "stop": "end_turn"}}}}), flush=True)
'''


class FakeTelegram(http.server.BaseHTTPRequestHandler):
    updates, sent = [], []

    def do_POST(self):
        fields = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = self.path.rsplit("/", 1)[1]
        result = True
        if method == "getMe":
            result = {"username": "TestBot"}
        elif method == "getUpdates":
            result = [u for u in self.updates if u["update_id"] >= fields["offset"]]
        elif method == "sendMessage":
            self.sent.append((fields["chat_id"], fields["text"]))
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def update(number, user, text, chat=None, kind="private"):
    return {"update_id": number, "message": {"message_id": number, "from": {"id": user, "first_name": "Ada"},
                                             "chat": {"id": chat or user, "type": kind}, "text": text}}


class HtmlOfTest(unittest.TestCase):
    def test_markdown_becomes_telegram_html(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("tg", PLUGIN)
        tg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tg)
        out = tg.html_of("**b** *i* `a_b` [l](https://x.y) 2 * 3 < 4\n- item\n\n| a | b |\n|---|---|\n| 1 | 2 |")
        self.assertEqual(out.split("\n")[0], '<b>b</b> <i>i</i> <code>a_b</code> <a href="https://x.y">l</a> 2 * 3 &lt; 4')
        self.assertIn("\u2022 item", out)
        self.assertIn("<pre>| a | b |\n| 1 | 2 |</pre>", out)
        self.assertTrue(tg.IMAGE.match("![a graph](/tmp/g.png)"))


class TelegramPluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name).resolve()
        (self.home / "sessions").mkdir()
        stub = self.home / "mote-stub"
        stub.write_text(textwrap.dedent(STUB).format(python=sys.executable))
        stub.chmod(0o755)
        FakeTelegram.updates, FakeTelegram.sent = [], []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        os.environ["MOTE_HOME"] = str(self.home)
        spec = importlib.util.spec_from_file_location("telegram_plugin", PLUGIN)
        assert spec and spec.loader
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.bridge = self.plugin.Bridge({"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_USERS": "7",
                                          "TELEGRAM_API": f"http://127.0.0.1:{self.server.server_port}"}, mote=str(stub))
        self.bridge.name = "testbot"

    def tearDown(self):
        for chat in self.bridge.chats.values():
            chat.close()
        self.server.shutdown()
        self.server.server_close()
        os.environ.pop("MOTE_HOME", None)
        self.tmp.cleanup()

    def poll(self, *updates, replies=1):
        FakeTelegram.updates = list(updates)
        before = len(FakeTelegram.sent)
        self.bridge.poll(wait=0)
        deadline = time.monotonic() + 10
        while len(FakeTelegram.sent) < before + replies and time.monotonic() < deadline:
            time.sleep(0.02)
        return FakeTelegram.sent[before:]

    def test_an_allowed_user_gets_the_answer_and_a_stranger_gets_nothing(self):
        sent = self.poll(update(1, 9, "let me in"), update(2, 7, "hello"))
        self.assertEqual(sent, [(7, "you said hello")])
        self.assertEqual(self.bridge.state["offset"], 3)
        self.assertEqual(json.loads((self.home / "plugins" / "telegram.json").read_text())["sessions"],
                         {"7": "20261202-120000-abcd"})

    def test_follow_up_while_sending_the_final_answer_starts_its_own_turn(self):
        # The stub emits idle before reading the follow-up, so left comes after idle.
        send = self.bridge.telegram.say
        def follow_up(chat, text):
            if text == "you said first":
                self.bridge.handle(update(2, 7, "second"))
            send(chat, text)
        self.bridge.telegram.say = follow_up
        self.assertEqual(self.poll(update(1, 7, "first"), replies=2),
                         [(7, "you said first"), (7, "you said second")])
        self.assertEqual(self.bridge.chats[7].waiting, {})
        self.assertEqual(self.poll(update(3, 7, "third")), [(7, "you said third")])

    def test_new_drops_the_session(self):
        self.poll(update(1, 7, "hello"))
        (self.home / "sessions" / "20261202-120000-abcd.jsonl").write_text("")
        sent = self.poll(update(2, 7, "/new"))
        self.assertEqual(sent, [(7, "A new session starts with your next message.")])
        self.assertEqual(self.bridge.state["sessions"], {})
        self.assertEqual(self.poll(update(3, 7, "hi")), [(7, "you said hi")])  # not "again:": no --session

    def test_a_long_answer_arrives_in_pieces_that_telegram_takes(self):
        sent = self.poll(update(1, 7, "long"), replies=3)
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(text) <= self.plugin.LIMIT for _, text in sent))
        self.assertEqual("\n".join(text for _, text in sent).split("\n")[-1], "line 1199")

    def test_a_group_message_reaches_the_agent_only_when_it_names_the_bot(self):
        sent = self.poll(update(1, 7, "lunch?", chat=-5, kind="group"),
                         update(2, 7, "@TestBot status?", chat=-5, kind="group"))
        self.assertEqual(sent, [(-5, "you said Ada: @TestBot status?")])

    def test_nothing_starts_without_the_list_of_users(self):
        run = subprocess.run([sys.executable, str(PLUGIN)], capture_output=True, text=True,
                             env={"MOTE_HOME": str(self.home), "TELEGRAM_BOT_TOKEN": "t", "PATH": os.environ["PATH"]})
        self.assertEqual(run.returncode, 1)
        self.assertIn("TELEGRAM_ALLOWED_USERS", run.stderr)

    def test_mote_runs_a_plugin_that_the_config_names(self):
        (self.home / "plugins").mkdir(exist_ok=True)
        (self.home / "plugins" / "hello.py").write_text("import sys\nprint('plugin got', sys.argv[1:])\n")
        env = {"MOTE_HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT)}
        (self.home / "config.json").write_text(json.dumps({"plugins": ["hello"]}))
        run = subprocess.run([sys.executable, "-m", "mote.cli", "hello", "a", "b"], capture_output=True, text=True, env=env)
        self.assertEqual(run.stdout.strip(), "plugin got ['a', 'b']")
        self.assertEqual(run.returncode, 0)
        (self.home / "config.json").write_text(json.dumps({"tools": []}))  # a home that names no plugin runs none
        run = subprocess.run([sys.executable, "-m", "mote.cli", "hello", "-h"], capture_output=True, text=True, env=env)
        self.assertNotIn("plugin got", run.stdout)


if __name__ == "__main__":
    unittest.main()
