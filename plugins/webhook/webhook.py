"""Webhooks for mote: an event that a service posts starts one mote run.

A plugin, not a part of mote: one file that speaks the protocol of `mote --json` (README, "For a client") and plain
HTTP, with the standard library only. To load it:

    cp plugins/webhook/webhook.py ~/.mote/plugins/webhook.py     # 1. the file, into the home
    "plugins": ["webhook"]                                       # 2. its name, in config.json
    mote webhook                                                 # run it, and keep it running

It needs one secret, in `~/.mote/plugins/webhook.env` (or the environment):

    WEBHOOK_SECRET=...              16 characters or more. The sender signs each body with it (HMAC SHA-256 in the
                                    header X-Hub-Signature-256, as GitHub does); nothing unsigned gets an answer
    WEBHOOK_LISTEN=127.0.0.1:8644   optional: where it listens
    WEBHOOK_TIMEOUT=3600            optional: the seconds one run may take

A route is one file, `webhooks/<name>.md` in the home, and its address is `POST /webhooks/<name>`:

    ---
    senders: ada, grace             who may start a run: the `sender.login` of the event. `*` is anyone the secret lets in
    events: issues, issue_comment   optional: the kinds of event (the header X-GitHub-Event) it takes
    only: action=opened|reopened    optional: fields of the event that must hold one of these values, separated by commas
    tools: bash,mcp                 optional: fewer tools for these runs, as `mote --tools`
    model: sonnet                   optional: a name from `models` in config.json
    ---
    Issue {issue.number} in {repository.full_name} was opened: {issue.title}

The agent has a shell and asks no permission, and the text of an event is written by whoever caused it. So the list
of senders is not optional, and it is checked here, in code, before any model sees a word.

    mote webhook            answer the events, until stopped
    mote webhook routes     the routes, and why one is left out
"""
import hashlib
import hmac
import http.server
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time

HOME = pathlib.Path(os.environ.get("MOTE_HOME", "~/.mote")).expanduser().resolve()
STATE = HOME / "plugins" / "webhook.json"   # the deliveries already taken, so one that is sent again starts nothing
LOG = HOME / "plugins" / "webhook.jsonl"    # one line for each run
LARGEST = 5_000_000  # bytes of one event
VALUE = 20_000       # characters of one field of an event in a prompt
REMEMBERED = 1000    # deliveries
WAITING = 100        # runs that wait for the one that runs
FIELD = re.compile(r"\{([A-Za-z_][\w.]*)\}")


def secrets():
    """The environment, then plugins/webhook.env of the home."""
    found = {}
    try:
        for line in (HOME / "plugins" / "webhook.env").read_text().splitlines():
            name, mark, value = line.strip().partition("=")
            if mark and not name.startswith("#"):
                found[name.strip()] = value.strip().strip("\"'")
    except OSError:
        pass
    return {**found, **{k: v for k, v in os.environ.items() if k.startswith("WEBHOOK_")}}


def names(text):
    return [name.strip() for name in (text or "").split(",") if name.strip()]


def route(name):
    """(keys, prompt, fault) of webhooks/<name>.md. A route with a fault takes no event."""
    if not re.fullmatch(r"[A-Za-z0-9][\w-]*", name or ""):
        return {}, "", "not a name of a route"
    try:
        text = (HOME / "webhooks" / f"{name}.md").read_text(errors="replace")
    except OSError:
        return {}, "", "no such file"
    m = re.match(r"---\n(.*?)\n---\n?(.*)", text, re.S)
    if not m:
        return {}, "", "no lines between --- at the top"
    pairs = (line.split(":", 1) for line in m.group(1).splitlines() if ":" in line and not line.startswith("#"))
    keys, prompt = {k.strip(): v.strip() for k, v in pairs}, m.group(2).strip()
    if not names(keys.get("senders")):
        return keys, prompt, "no `senders`: name who may start a run, or `*` for anyone the secret lets in"
    return keys, prompt, "" if prompt else "no prompt below the keys"


def look(event, path):
    """The value at `issue.user.login` in an event, or None."""
    for part in path.split("."):
        if isinstance(event, dict):
            event = event.get(part)
        elif isinstance(event, list) and part.isdigit() and int(part) < len(event):
            event = event[int(part)]
        else:
            return None
    return event


def shown(value):
    text = "" if value is None else value if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= VALUE else text[:VALUE] + f" (cut: {len(text):,} characters in all)"


def fill(prompt, event, more):
    """The prompt with each {field.of.the.event} put in, once: braces inside a value stay as they came."""
    return FIELD.sub(lambda m: shown(more[m.group(1)] if m.group(1) in more else look(event, m.group(1))), prompt)


def skip(keys, kind, event):
    """Why this event starts no run on this route, or ''."""
    if names(keys.get("events")) and kind not in names(keys["events"]):
        return f"the route does not take `{kind}` events"
    allowed, sender = names(keys["senders"]), look(event, "sender.login")
    if "*" not in allowed and (not isinstance(sender, str) or sender.lower() not in [name.lower() for name in allowed]):
        return "the sender is not one of `senders`"
    for rule in names(keys.get("only")):
        path, _, values = rule.partition("=")
        if shown(look(event, path.strip())) not in [value.strip() for value in values.split("|")]:
            return f"`only` wants {rule}"
    return ""


class Hooks:
    def __init__(self, settings, mote=None):
        self.secret = settings["WEBHOOK_SECRET"].encode()
        self.timeout = float(settings.get("WEBHOOK_TIMEOUT") or 3600)
        self.mote = mote or os.environ.get("MOTE_BIN", "mote")
        self.lock = threading.Lock()
        self.runs = queue.Queue(WAITING)
        try:
            self.seen = list(json.loads(STATE.read_text())["seen"])
        except (OSError, ValueError, KeyError, TypeError):
            self.seen = []
        threading.Thread(target=self.work, daemon=True).start()

    def signed(self, body, signature):
        mine = "sha256=" + hmac.new(self.secret, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(mine.encode(), (signature or "").strip().encode())

    def take(self, name, headers, body):
        """(status, text) for one POST. Nothing is read of an event before its signature holds."""
        if not self.signed(body, headers.get("X-Hub-Signature-256")):
            return 401, "the signature is missing or wrong"
        kind = headers.get("X-GitHub-Event") or ""
        if kind == "ping":
            return 200, "pong"
        keys, prompt, fault = route(name)
        if fault:
            print(f"webhook: {name}: {fault}", file=sys.stderr)
            return 404, "no such route"
        try:
            event = json.loads(body)
        except ValueError:
            return 400, "the body is not JSON (send application/json)"
        why = skip(keys, kind, event)
        if why:
            return 200, f"skipped: {why}"
        delivery = headers.get("X-GitHub-Delivery") or hashlib.sha256(body).hexdigest()[:32]
        with self.lock:
            if f"{name}/{delivery}" in self.seen:
                return 200, "skipped: this delivery was taken before"
            try:
                self.runs.put_nowait((name, delivery, keys, fill(prompt, event, {"event": kind, "delivery": delivery})))
            except queue.Full:
                return 503, "too many runs wait: send it again later"
            self.seen = (self.seen + [f"{name}/{delivery}"])[-REMEMBERED:]
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps({"seen": self.seen}))
        return 202, "taken"

    def work(self):
        while True:
            name, delivery, keys, prompt = self.runs.get()
            start, result = time.time(), {}
            try:
                result = self.run(keys, prompt)
            except Exception as error:
                result = {"stop": "error", "text": f"{type(error).__name__}: {error}"}
            line = {"at": int(start), "secs": round(time.time() - start, 1), "route": name, "delivery": delivery, **result}
            with LOG.open("a") as log:
                log.write(json.dumps(line) + "\n")
            print(f"webhook: {name} {delivery}: {result.get('stop')}", file=sys.stderr)
            self.runs.task_done()

    def run(self, keys, prompt):
        """One event, one session: the prompt goes in as a line, never as an argument that `ps` shows."""
        flags = [flag for key, flag in (("tools", "--tools"), ("model", "-m")) if keys.get(key) for flag in (flag, keys[key])]
        proc = subprocess.Popen([self.mote, "--json", *flags], cwd=HOME, env=dict(os.environ, MOTE_HOME=str(HOME)),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        late = threading.Timer(self.timeout, proc.kill)
        late.start()
        result = {"stop": "ended early", "text": ""}
        try:
            proc.stdin.write(json.dumps({"type": "prompt", "text": prompt}) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                event = json.loads(line)
                kind, patch = event.get("type"), event.get("patch") or {}
                if kind == "session":
                    result["session"] = event.get("id")
                elif kind == "error":
                    result.update(stop="error", text=str(event.get("message") or "an error"))
                    break
                for message in (patch.get("messages") or {}).values() if kind == "state" else ():
                    result["text"] = ((message or {}).get("text") or result["text"])[:2000]
                if kind == "state" and patch.get("state") == "idle":
                    result["stop"] = patch.get("stop") or "idle"
                    break
        finally:
            if not late.is_alive():
                result["stop"] = "timeout"
            late.cancel()
            proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
        return result

    def server(self, listen):
        hooks = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, status, text):
                body = (text + "\n").encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.answer(*((200, "ok") if self.path == "/health" else (404, "not here")))

            def do_POST(self):
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    size = -1
                if not 0 <= size <= LARGEST:
                    self.close_connection = True  # the body was not read, so the connection cannot be used again
                    return self.answer(413, "the body is too large, or has no length")
                body = self.rfile.read(size)
                where, _, name = self.path.partition("?")[0].rstrip("/").rpartition("/")
                if where != "/webhooks":
                    return self.answer(404, "not here")
                self.answer(*hooks.take(name, self.headers, body))

            def log_message(self, format, *args):
                pass

        host, _, port = listen.rpartition(":")
        return http.server.ThreadingHTTPServer((host or "127.0.0.1", int(port)), Handler)


def main(argv):
    if argv == ["routes"]:
        for path in sorted((HOME / "webhooks").glob("*.md")):
            keys, _, fault = route(path.stem)
            print(f"{path.stem}: left out: {fault}" if fault else
                  f"{path.stem}: POST /webhooks/{path.stem}  senders: {keys['senders']}"
                  + "".join(f"  {key}: {keys[key]}" for key in ("events", "only", "tools", "model") if keys.get(key)))
        return
    if argv:
        sys.exit((__doc__ or "").strip())
    settings = secrets()
    if len(settings.get("WEBHOOK_SECRET") or "") < 16:
        sys.exit("webhook: set WEBHOOK_SECRET, 16 characters or more, in plugins/webhook.env of the home.")
    server = Hooks(settings).server(settings.get("WEBHOOK_LISTEN") or "127.0.0.1:8644")
    print(f"webhook: listens on {server.server_address[0]}:{server.server_address[1]} with the home {HOME}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main(sys.argv[1:])
