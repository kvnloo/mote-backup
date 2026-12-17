"""mote serve: the agent behind an API that it speaks itself. One process answers
POST /v1/chat/completions as OpenAI does: the last user message is the prompt, and the answer of the turn
is the reply. So any client of that API can talk to the agent, and a calendar event can send what it said
to this or another mote.

The agent keeps its own history: requests with the same `user` are one session, and earlier messages in
a request are not read. Pictures in the message go to the model.
With `"stream": true` the text arrives as the model writes it, as chat completion chunks.
GET /v1/state gives what the agent does now (see state.py), and PATCH /v1/state lets the client write its own
part of it. One turn runs at a time; a read or a write of the state does not wait for it. Every request needs the key in MOTE_KEY."""
import contextlib
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import home, providers, state

TURN = threading.Lock()  # one turn at a time; reads of the state do not wait for it


def session(user):
    """The session file of one sender: the same sender continues the same chat."""
    if not user:
        return home.new_session_path()
    mark = hashlib.sha256(str(user).encode()).hexdigest()[:12]
    found = sorted(home.sessions().glob(f"*-{mark}.*"))  # also the state a client wrote before the first prompt
    name = found[-1].name.split(".")[0] if found else f"{time.strftime('%Y%m%d-%H%M%S')}-{mark}"
    return home.sessions() / f"{name}.jsonl"


def sessions():
    """One line for each session with a person: who, how long it has been quiet, who spoke last and what was said."""
    rows = []
    for path in home.sessions().glob("*.state.json"):
        now = state.read(path.with_suffix(""))  # the state is named after its session
        said = max((now.get("messages") or {}).values(), key=lambda m: m.get("at", 0), default={})
        if now.get("user"):
            mine = now.get("state") == "idle" and said.get("at", 0) >= now.get("asked", 0)
            rows.append((now.get("at", 0), f"{now['user']} · {now.get('state', 'idle')} · quiet {max(0, time.time() - now.get('at', 0)) / 3600:.1f}h"
                         f" · last word: {'mine' if mine else 'theirs'} · {' '.join(said.get('text', '').split())[:100]}"))
        elif now.get("state") == "running" and time.time() - now.get("at", 0) < 86400 and path != state.file(os.environ.get("MOTE_SESSION") or "-"):
            # a run with no person, of an event or of another mote: its id, and what it says it does (its plan, or the call it is in)
            doing = now.get("plan") or next((c.get("title", "") for c in reversed((now.get("tool_calls") or {}).values()) if c.get("status") == "in_progress"), "")
            rows.append((now.get("at", 0), f"{now.get('session') or path.name.split('.')[0]} · running {max(0, time.time() - now.get('since', 0)) / 60:.0f}m · {' '.join(doing.split())[:100]}"))
    return "\n".join(row for _, row in sorted(rows)) or "no sessions with a person, and no other run"


def say(user, text):
    """The agent writes to a session without being asked: an old one that went quiet, a new one, or one in a turn. The
    client of that session gets it as a message in the state, and the session has it in its history as a note."""
    from .agent import Agent
    named, cfg = home.sessions() / f"{os.path.basename(str(user))}.jsonl", home.config()
    path = named if named.exists() else session(user)  # a session by its id, as `mote sessions` gives it for a run, or by its person
    previous = state.read(path)
    if previous.get("state") == "running":  # the turn takes it from its state after its next tool calls, or keeps it as a note at its end
        sender = Path(os.environ["MOTE_SESSION"]).stem if os.environ.get("MOTE_SESSION") else "a terminal"
        state.change(path, {"inbox": {f"said-{time.time_ns()}": {"text": text, "from": sender}}})
        return f"{user} is in a turn now: it gets this after its next tool calls"
    agent = Agent(cfg, resume=path if path.exists() else None, provider=type("", (), {"name": cfg["provider"]}))
    agent.path = path
    agent._add({"role": "user", "content": f"(You wrote this to this session yourself, with `mote sessions say`, without being asked: {text})"})
    last = max((m["at"] for m in (previous.get("messages") or {}).values()), default=0)
    at = max(round(time.time(), 2), round(last + 0.01, 2))
    agent._state(user=str(user), state="idle", since=at, stop="said", messages={f"said-{time.time_ns()}": {"text": text, "at": at}})
    return f"sent to {user}"


def prompt(body):
    """(text, image blocks) of the last user message of a request."""
    last = next((m for m in reversed(body.get("messages") or []) if isinstance(m, dict) and m.get("role") == "user"), {})
    content = last.get("content") or ""
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else [{"type": "text", "text": str(content)}]
    images = [providers.image(b["image_url"]["url"]) for b in blocks if b.get("type") == "image_url"]
    text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    return text, images, str(last.get("name") or "")  # `name` is who wrote it, in a session with more than one person


def answer(text, images, user, provider=None, on_text=None, cfg=None, name=""):
    """One turn. Returns (ok, the answer or the reason it failed, the agent). With a `name`, the session has several
    writers: the prompt says who wrote, and an answer of [SILENT] is no answer, as nobody may have asked the agent."""
    from .agent import Agent
    from .cli import run_turn
    notes = []
    with TURN:  # the session is looked up here, not before the wait: a write of the client may have made its files meanwhile
        path = session(user)
        agent = Agent(cfg or home.config(), resume=path if path.exists() else None, provider=provider)
        agent.path, agent.user = path, name or user
        if user:
            agent._state(user=str(user), **({"users": {name: round(time.time(), 2)}} if name else {}))  # who the session is with, so the agent can list its sessions and write to one
        agent.sink = lambda e: notes.append(e["text"]) if e["type"] == "note" else on_text and e["type"] == "text" and on_text(e["text"])
        ok = run_turn(agent, f"{name}: {text}" if name else text, images) == 0
    if ok and name and "[SILENT]" in agent.answer:
        agent.answer = ""
    return ok, agent.answer if ok else (notes[-1] if notes else "the turn failed"), agent


def reply(agent, text):
    used, model = agent.total, agent.cfg["model"]
    read = used["in"] + used["read"] + used["write"]
    return {"id": f"chatcmpl-{agent.path.stem}", "object": "chat.completion", "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": read, "completion_tokens": used["out"], "total_tokens": read + used["out"]}}


def events(text=None, done=None, error=None):
    """The server-sent events for one step of a streamed reply: its start (no argument), a piece of text, the
    end (done is the whole reply as `reply` makes it), or a failure."""
    if error:
        data = {"type": "error", "error": {"type": "api_error", "message": error}}
    else:
        delta = {"role": "assistant"} if text is None and not done else {"content": text} if text else {}
        data = {"object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": delta, "finish_reason": "stop" if done else None}], **({"usage": done["usage"]} if done else {})}
    return f"data: {json.dumps(data)}\n\n" + ("data: [DONE]\n\n" if done or error else "")


def handler(key, provider=None):
    class Handler(BaseHTTPRequestHandler):
        def send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def fail(self, status, kind, message):
            self.send(status, {"type": "error", "error": {"type": kind, "message": message}})

        def allowed(self):
            given = self.headers.get("Authorization", "").removeprefix("Bearer ")
            return hmac.compare_digest(given.encode(), key.encode()) or self.fail(401, "authentication_error", "wrong or missing key")

        def state_of(self):
            """(the session file that a /v1/state request names, its query). The file is None after a refusal."""
            url = urllib.parse.urlsplit(self.path)
            ask = dict(urllib.parse.parse_qsl(url.query))
            if not self.allowed():
                return None, ask
            if url.path.rstrip("/") != "/v1/state" or not (ask.get("user") or ask.get("session")):
                return self.fail(404, "not_found_error", f"{self.command} /v1/state?user=... or ?session=..."), ask
            name = os.path.basename(ask.get("session", ""))
            return home.sessions() / f"{name}.jsonl" if name else session(ask["user"]), ask

        def do_GET(self):
            """GET /v1/state?user=<the user of the chat> or ?session=<id>: the state, whole. With `at` (the `at` of the
            state the client has) and `wait` (seconds), the answer comes when the state is another one, or the time is up."""
            path, ask = self.state_of()
            if not path:
                return
            until = time.time() + min(float(ask.get("wait") or 0), 60)
            while (now := state.read(path)).get("at") == float(ask.get("at") or -1) and time.time() < until:
                time.sleep(0.1)
            self.send(200, now) if now else self.fail(404, "not_found_error", "no state for this session yet")

        def do_PATCH(self):
            """PATCH /v1/state?user=... or ?session=...: the client changes its own part of the state. The body is a merge
            patch of the state as GET gives it, with `client` as its only key. The answer is the new state. No turn starts:
            the model is told of the change with the next prompt."""
            path, ask = self.state_of()
            if not path:
                return
            if ask.get("session") and not state.read(path):  # a user may be new; a session named by its id must be there
                return self.fail(404, "not_found_error", "no state for this session yet")
            try:
                patch = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except (ValueError, RecursionError):
                patch = None
            if not state.owned(patch):
                return self.fail(400, "invalid_request_error", 'the body is a JSON merge patch with the one key "client"')
            self.send(200, state.change(path, patch))

        def do_POST(self):
            if not self.allowed():
                return
            if not self.path.split("?")[0].rstrip("/").endswith("/chat/completions"):
                return self.fail(404, "not_found_error", "POST /v1/chat/completions")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                text, images, name = prompt(body)
            except (ValueError, AttributeError, KeyError, TypeError):
                return self.fail(400, "invalid_request_error", "the body is not a request with messages")
            if not text and not images:
                return self.fail(400, "invalid_request_error", "no user message with text or a picture")
            try:  # before any reply: a wrong name must be an error, not a run on another model
                cfg = home.choose(home.config(), body.get("model"))
            except LookupError as e:
                return self.fail(404, "not_found_error", e.args[0])
            user = body.get("user")
            if not body.get("stream"):
                ok, said, agent = answer(text, images, user, provider, cfg=cfg, name=name)
                return self.send(200, reply(agent, said)) if ok else self.fail(502, "api_error", said)

            def write(**step):  # a client that went away must not stop the turn
                with contextlib.suppress(OSError):
                    self.wfile.write(events(**step).encode())
                    self.wfile.flush()

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            write()
            ok, said, agent = answer(text, images, user, provider, lambda piece: write(text=piece), cfg, name)
            write(done=reply(agent, said)) if ok else write(error=said)

        def log_message(self, *args):  # no line per request on stderr
            pass

    return Handler


def serve(address="127.0.0.1:8642"):
    key = os.environ.get("MOTE_KEY", "")
    if len(key) < 16:  # without a key, any page in a browser on this machine could give the agent a prompt
        raise SystemExit("mote serve: set MOTE_KEY to a secret of 16 or more characters; clients send it as the API key")
    host, _, port = address.rpartition(":")
    server = ThreadingHTTPServer((host or "127.0.0.1", int(port)), handler(key))
    print(f"mote serve: http://{server.server_address[0]}:{server.server_address[1]}/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
