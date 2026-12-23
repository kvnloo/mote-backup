"""Telegram for mote: each Telegram chat is one mote session.

A plugin, not a part of mote: one file that speaks the protocol of `mote --json` (README, "For a client") and the
Bot API of Telegram, with the standard library only. To load it:

    cp plugins/telegram/telegram.py ~/.mote/plugins/telegram.py     # 1. the file, into the home
    "plugins": ["telegram"]                                         # 2. its name, in config.json
    mote telegram                                                   # run it, and keep it running

It needs two secrets, in `~/.mote/plugins/telegram.env` (or the environment):

    TELEGRAM_BOT_TOKEN=...            from @BotFather
    TELEGRAM_ALLOWED_USERS=123,456    the Telegram user IDs that may talk to the agent; nobody else gets an answer.
                                      `123:ada` also names the person: their messages go with `"user": "ada"`, so
                                      the agent reads users/ada.md of the home

The agent has a shell with no permission prompts, so the list of users is not optional: without it nothing starts.

    mote telegram                       answer the chats, until stopped
    mote telegram send <chat> <text>    write to a chat without being asked ("-" reads the text from stdin)

In a chat: `/new` starts a new session, `/stop` ends the turn that runs. A message that comes while a turn runs goes
to that turn. A photo goes to the model; any other file is saved under `plugins/telegram-files/` and named to the
agent. In a group the agent gets only the messages that name it or answer it.
"""
import base64
import html
import json
import os
import pathlib
import html
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HOME = pathlib.Path(os.environ.get("MOTE_HOME", "~/.mote")).expanduser().resolve()
STATE = HOME / "plugins" / "telegram.json"
LIMIT = 4000  # Telegram takes 4,096 characters in one message
IMAGE = re.compile(r"^!\[(?P<caption>[^\]]*)\]\((?P<path>/[^)]+)\)$")
MULTIPART = "moteseparation"  # the boundary of a file upload; any string no field of ours contains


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


def thread_field(thread):
    """Telegram's field for a forum topic, or nothing for a chat that has none."""
    return {"message_thread_id": int(thread)} if thread else {}


class Telegram:
    def __init__(self, token, api=None):
        self.base = (api or "https://api.telegram.org").rstrip("/")
        self.token = token

    def call(self, method, wait=30, files=None, **fields):
        if files:  # a picture or a document: a form, not JSON
            body = b""
            for name, value in fields.items():
                body += (f'--{MULTIPART}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                         f"{value}\r\n").encode()
            for name, path in files.items():
                body += (f'--{MULTIPART}\r\nContent-Disposition: form-data; name="{name}"; '
                         f'filename="{pathlib.Path(path).name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
                         ).encode() + pathlib.Path(path).read_bytes() + b"\r\n"
            body += f"--{MULTIPART}--\r\n".encode()
            headers = {"Content-Type": f"multipart/form-data; boundary={MULTIPART}"}
        else:
            body, headers = json.dumps(fields).encode(), {"Content-Type": "application/json"}
        request = urllib.request.Request(f"{self.base}/bot{self.token}/{method}", data=body, headers=headers)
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

    def say(self, chat, text, thread=None):
        """Send a text. A line `![caption](/path/file.png)` (or `MEDIA:/path`) goes as a picture or file; the rest as
        text in pieces that Telegram takes, with **bold**, `code` and [links](url) as Telegram HTML."""
        sent, buffer = None, []
        def flush():
            nonlocal sent, buffer
            chunk, buffer = "\n".join(buffer).strip(), []
            if chunk:
                sent = self.say_text(chat, chunk, thread) or sent
        for line in text.strip().splitlines():
            m = IMAGE.match(line.strip())
            if m and pathlib.Path(m.group("path")).is_file():
                flush()
                sent = self.send_file(chat, m.group("path"), m.group("caption") or None, thread) or sent
            else:
                buffer.append(line)
        flush()
        return sent

    def say_text(self, chat, text, thread=None):
        sent = None
        while text:
            cut = len(text) if len(text) <= LIMIT else (text.rfind("\n", 0, LIMIT) + 1 or LIMIT)
            piece, text = text[:cut].strip() or "…", text[cut:].strip()
            try:
                sent = self.call("sendMessage", chat_id=chat, text=html_of(piece), parse_mode="HTML", **thread_field(thread))
            except RuntimeError as error:
                if "HTTP 400" not in str(error):
                    raise
                sent = self.call("sendMessage", chat_id=chat, text=piece, **thread_field(thread))  # plain, when the HTML was refused
        return sent

    def send_file(self, chat, path, caption=None, thread=None):
        """Send one picture or document from a path, with an optional caption. Pictures go as pictures."""
        suffix = pathlib.Path(path).suffix.lower()
        method, field = ("sendPhoto", "photo") if suffix in (".png", ".jpg", ".jpeg", ".webp") else (
            "sendDocument", "document")
        fields = {"chat_id": chat, **thread_field(thread)}
        if caption:
            fields["caption"] = caption[:1024]  # Telegram's own limit on a caption; the rest is a text message
        return self.call(method, files={field: path}, **fields)


def html_of(text):
    """Markdown as Telegram takes it. Code and tables stay as typed in <code>/<pre>; bold, italic, strike, links,
    headings, bullets and quotes are converted; everything else is escaped."""
    kept = []
    def keep(markup):
        kept.append(markup)
        return f"\x00{len(kept) - 1}\x00"
    text = html.escape(text, quote=False)
    text = re.sub(r"```[^\n`]*\n?(.*?)```", lambda m: keep("<pre>" + m.group(1).rstrip() + "</pre>"), text, flags=re.S)
    text = re.sub(r"(?:^\|.*\|[ \t]*(?:\n|$))+", lambda m: keep("<pre>" + re.sub(r"(?m)^\|[-:| \t]+\|[ \t]*\n?", "", m.group(0)).replace("**", "").replace("`", "").rstrip() + "</pre>") + "\n", text, flags=re.M)
    text = re.sub(r"`([^`\n]+)`", lambda m: keep("<code>" + m.group(1) + "</code>"), text)
    text = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", lambda m: keep('<a href="' + m.group(2).replace('"', "%22") + '">' + m.group(1) + "</a>"), text)
    text = re.sub(r"https?://[^\s<>]+", lambda m: keep(m.group(0)), text)
    text = re.sub(r"^#{1,6} +(.+)$", lambda m: "<b>" + m.group(1).replace("**", "") + "</b>", text, flags=re.M)
    text = re.sub(r"\*\*([^\n]+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*([^\s*][^*\n]*?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_([^\s_][^_\n]*?)(?<!\s)_(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"~~([^\n]+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"^([ \t]*)[-*] +", r"\1• ", text, flags=re.M)
    text = re.sub(r"(?:^&gt; ?.*(?:\n|$))+", lambda m: "<blockquote>" + re.sub(r"(?m)^&gt; ?", "", m.group(0)).rstrip() + "</blockquote>\n", text, flags=re.M)
    while "\x00" in text:
        text = re.sub("\x00(\\d+)\x00", lambda m: kept[int(m.group(1))], text)
    return text


class Chat:
    """One Telegram chat: one `mote --json` process, one session, one turn at a time."""

    def __init__(self, bridge, chat):
        self.bridge, self.id = bridge, chat
        self.proc = None
        self.busy = False
        self.user = ""  # who wrote last, by the name the allow list gives them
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
            self.write({"type": "prompt", "text": text, **({"images": images} if images else {}),
                        **({"user": self.user} if self.user else {})})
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
        self.allowed = {}  # Telegram user ID -> the name of the person in users/ of the home, or ""
        for user in settings.get("TELEGRAM_ALLOWED_USERS", "").split(","):
            number, _, name = user.strip().partition(":")
            if number.strip():
                self.allowed[number.strip()] = name.strip()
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
        self.chats[chat["id"]].user = self.allowed[str(sender.get("id"))]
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
        rest, file_path = argv[2:], None
        if "--file" in rest:  # the message goes as a caption of the file
            at = rest.index("--file")
            file_path = rest[at + 1]
            rest = rest[:at] + rest[at + 2:]
        text = sys.stdin.read() if rest == ["-"] else " ".join(rest)
        chat, _, thread = argv[1].partition(":")
        if file_path:
            sent = bridge.telegram.send_file(chat, file_path, caption=text or None, thread=thread or None)
            print(json.dumps({"ok": True, "message_id": sent.get("message_id")}))
            return
        bridge.telegram.say(chat, text, thread=thread or None)
        return
    if argv:
        sys.exit((__doc__ or "").strip())
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main(sys.argv[1:])
