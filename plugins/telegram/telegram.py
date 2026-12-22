"""Telegram for mote: each Telegram chat is one mote session.

A plugin, not a part of mote: one file that speaks the protocol of `mote --json` (README, "For a client") and the
Bot API of Telegram, with the standard library only. To load it:

    cp plugins/telegram/telegram.py ~/.mote/plugins/telegram.py     # 1. the file, into the home
    "plugins": ["telegram"]                                         # 2. its name, in config.json
    mote telegram                                                   # run it, and keep it running

It needs two secrets, in `~/.mote/plugins/telegram.env` (or the environment):

    TELEGRAM_BOT_TOKEN=...            from @BotFather
    TELEGRAM_ALLOWED_USERS=123,456    the Telegram user IDs that may talk to the agent; nobody else gets an answer

The agent has a shell with no permission prompts, so the list of users is not optional: without it nothing starts.

    mote telegram                       answer the chats, until stopped
    mote telegram send <chat> <text>    write to a chat without being asked ("-" reads the text from stdin)

In a chat: `/new` starts a new session, `/stop` ends the turn that runs. A message that comes while a turn runs goes
to that turn. A photo goes to the model; any other file is saved under `plugins/telegram-files/` and named to the
agent. In a group the agent gets only the messages that name it or answer it.
"""
import base64
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HOME = pathlib.Path(os.environ.get("MOTE_HOME", "~/.mote")).expanduser().resolve()
STATE = HOME / "plugins" / "telegram.json"
LIMIT = 4000  # Telegram takes 4,096 characters in one message


def secrets():
    """The environment, then plugins/telegram.env of the home."""
    found = {}
    try:
        for line in (HOME / "plugins" / "telegram.env").read_text().splitlines():
            name, mark, value = line.strip().partition("=")
            if mark and not name.startswith("#"):
                found[name.strip()] = value.strip().strip("\"'")
    except OSError:
        pass
    return {**found, **{k: v for k, v in os.environ.items() if k.startswith("TELEGRAM_")}}


class Telegram:
    def __init__(self, token, api=None):
        self.base = (api or "https://api.telegram.org").rstrip("/")
        self.token = token

    def call(self, method, wait=30, **fields):
        request = urllib.request.Request(f"{self.base}/bot{self.token}/{method}", data=json.dumps(fields).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=wait) as response:
                return json.load(response)["result"]
        except urllib.error.HTTPError as error:  # the message of Telegram, and never the address: it has the token
            raise RuntimeError(f"Telegram refused {method}: HTTP {error.code} {error.read()[:200].decode(errors='replace')}") from None
        except (OSError, ValueError, KeyError) as error:
            raise RuntimeError(f"Telegram did not answer {method} ({type(error).__name__})") from None

    def file(self, file_id):
        path = self.call("getFile", file_id=file_id)["file_path"]
        try:
            with urllib.request.urlopen(f"{self.base}/file/bot{self.token}/{path}", timeout=60) as response:
                return pathlib.PurePosixPath(path).name, response.read()
        except OSError as error:
            raise RuntimeError(f"Telegram did not give the file ({type(error).__name__})") from None

    def say(self, chat, text):
        """Send a text in pieces that Telegram takes, cut at a line end where there is one."""
        text = text.strip()
        while text:
            cut = len(text) if len(text) <= LIMIT else (text.rfind("\n", 0, LIMIT) + 1 or LIMIT)
            self.call("sendMessage", chat_id=chat, text=text[:cut].strip() or "…")
            text = text[cut:].strip()


class Chat:
    """One Telegram chat: one `mote --json` process, one session, one turn at a time."""

    def __init__(self, bridge, chat):
        self.bridge, self.id = bridge, chat
        self.proc = None
        self.busy = False
        self.handoff = threading.Lock()
        self.waiting = {}  # the messages that went to a running turn and have no `taken` yet
        self.inbox = queue.Queue()
        threading.Thread(target=self.work, daemon=True).start()

    def write(self, event):
        self.proc.stdin.write(json.dumps(event) + "\n")
        self.proc.stdin.flush()

    def take(self, text, images, message_id):
        """From the poll thread: a text for a turn that runs goes to that turn, the rest waits for its own."""
        with self.handoff:
            if self.busy and not images:
                try:
                    self.waiting[str(message_id)] = text
                    return self.write({"type": "message", "id": str(message_id), "text": text})
                except (OSError, AttributeError, ValueError):
                    self.waiting.pop(str(message_id), None)
        self.inbox.put((text, images))

    def stop(self):
        if self.busy:
            try:
                self.write({"type": "stop"})
            except (OSError, AttributeError, ValueError):
                pass

    def close(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            for pipe in (self.proc.stdin, self.proc.stdout):
                try:
                    pipe.close()
                except (OSError, ValueError, AttributeError):
                    pass
            self.proc = None

    def work(self):
        while True:
            text, images = self.inbox.get()
            try:
                self.turn(text, images)
            except Exception as error:
                self.close()
                self.bridge.report(self.id, f"mote did not finish this turn: {error}")

    def typing(self):
        while self.busy:
            try:
                self.bridge.telegram.call("sendChatAction", chat_id=self.id, action="typing")
            except RuntimeError:
                pass
            time.sleep(4)

    def turn(self, text, images):
        if not self.proc or self.proc.poll() is not None:
            session = self.bridge.state["sessions"].get(str(self.id))
            known = session and (HOME / os.path.expanduser(os.environ.get("MOTE_SESSIONS") or "sessions") / f"{session}.jsonl").exists()
            self.proc = subprocess.Popen([self.bridge.mote, "--json", *(["--session", session] if known else [])],
                                         cwd=HOME, env=dict(os.environ, MOTE_HOME=str(HOME)), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, text=True, bufsize=1)
        idle = False
        self.busy = True
        threading.Thread(target=self.typing, daemon=True).start()
        try:
            self.write({"type": "prompt", "text": text, **({"images": images} if images else {})})
            sent = set()
            for line in self.proc.stdout:
                event = json.loads(line)
                kind, patch = event.get("type"), event.get("patch") or {}
                if kind == "session":
                    self.bridge.state["sessions"][str(self.id)] = event["id"]
                    self.bridge.save()
                elif kind == "error":
                    raise RuntimeError(event.get("message") or "an error")
                elif kind == "taken":
                    self.waiting.pop(event.get("id"), None)
                elif kind == "left" and event.get("id") in self.waiting:
                    self.inbox.put((self.waiting.pop(event["id"]), []))
                for key, message in (patch.get("messages") or {}).items() if kind == "state" else ():
                    said = (message or {}).get("text", "").strip()
                    if key not in sent and said and said != "[SILENT]":
                        sent.add(key)
                        self.bridge.telegram.say(self.id, said)
                if kind == "state" and patch.get("state") == "idle":
                    idle = True
                    return
            raise RuntimeError("mote ended before the turn did")
        finally:
            with self.handoff:
                self.busy = False
                # All taken events precede idle. A message sent while delivering the
                # answer can get its left after idle, when nobody reads stdout anymore.
                # On a broken stream we cannot tell which messages were taken.
                if idle:
                    for pending in self.waiting.values():
                        self.inbox.put((pending, []))
                self.waiting.clear()


class Bridge:
    def __init__(self, settings, mote=None):
        self.telegram = Telegram(settings.get("TELEGRAM_BOT_TOKEN", ""), settings.get("TELEGRAM_API"))
        self.allowed = {user.strip() for user in settings.get("TELEGRAM_ALLOWED_USERS", "").split(",") if user.strip()}
        self.mote = mote or os.environ.get("MOTE_BIN", "mote")
        self.chats = {}
        self.name = ""
        try:
            self.state = json.loads(STATE.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("offset", 0)
        self.state.setdefault("sessions", {})

    def save(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(self.state, indent=1) + "\n")

    def report(self, chat, text):
        try:
            self.telegram.say(chat, text)
        except RuntimeError as error:
            print(f"telegram: {error}", file=sys.stderr)

    def content(self, message):
        """The text and the pictures of one Telegram message, for the agent."""
        text, images = message.get("text") or message.get("caption") or "", []
        if message.get("photo"):
            _, data = self.telegram.file(message["photo"][-1]["file_id"])
            images.append("data:image/jpeg;base64," + base64.b64encode(data).decode())
        document = message.get("document") or message.get("voice") or message.get("audio") or message.get("video")
        if document:
            name, data = self.telegram.file(document["file_id"])
            folder = HOME / "plugins" / "telegram-files"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{message['message_id']}-{pathlib.PurePosixPath(document.get('file_name') or name).name}"
            path.write_bytes(data)
            text = f"{text}\n\n(A file came with this message: {path})".strip()
        return text, images

    def handle(self, update):
        message = update.get("message") or {}
        sender, chat = message.get("from") or {}, message.get("chat") or {}
        if not chat or str(sender.get("id")) not in self.allowed:
            return
        text = message.get("text") or message.get("caption") or ""
        if chat.get("type") != "private":
            answered = ((message.get("reply_to_message") or {}).get("from") or {}).get("username", "").lower()
            if f"@{self.name}" not in text.lower() and answered != self.name:
                return
        command = text.strip().split("@")[0]
        if command in ("/new", "/stop"):
            known = self.chats.get(chat["id"])
            if known:
                known.stop()
            if command == "/new":
                if known:
                    known.close()
                self.state["sessions"].pop(str(chat["id"]), None)
                self.save()
                self.report(chat["id"], "A new session starts with your next message.")
            return
        try:
            text, images = self.content(message)
        except RuntimeError as error:
            return self.report(chat["id"], str(error))
        if not text and not images:
            return
        if chat.get("type") != "private":
            text = f"{sender.get('first_name') or sender.get('username') or sender.get('id')}: {text}"
        if chat["id"] not in self.chats:
            self.chats[chat["id"]] = Chat(self, chat["id"])
        self.chats[chat["id"]].take(text, images, message.get("message_id"))

    def poll(self, wait=50):
        """One long poll: handle what came, and keep the place."""
        for update in self.telegram.call("getUpdates", wait=wait + 20, offset=self.state["offset"], timeout=wait,
                                         allowed_updates=["message"]):
            self.state["offset"] = update["update_id"] + 1
            self.save()
            try:
                self.handle(update)
            except Exception as error:
                print(f"telegram: an update was dropped ({type(error).__name__}: {error})", file=sys.stderr)

    def run(self):
        self.name = self.telegram.call("getMe")["username"].lower()
        print(f"telegram: @{self.name} answers {len(self.allowed)} user(s) with the home {HOME}", file=sys.stderr)
        failures = 0
        while True:
            try:
                self.poll()
                failures = 0
            except RuntimeError as error:  # for example HTTP 409: another program polls with the same token
                failures += 1
                print(f"telegram: {error}", file=sys.stderr)
                time.sleep(min(60, 2 ** failures))


def main(argv):
    settings = secrets()
    if not settings.get("TELEGRAM_BOT_TOKEN") or not settings.get("TELEGRAM_ALLOWED_USERS"):
        sys.exit("telegram: set TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USERS in plugins/telegram.env of the home.")
    bridge = Bridge(settings)
    if argv[:1] == ["send"] and len(argv) >= 3:
        text = sys.stdin.read() if argv[2:] == ["-"] else " ".join(argv[2:])
        return bridge.telegram.say(argv[1], text)
    if argv:
        sys.exit((__doc__ or "").strip())
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main(sys.argv[1:])
