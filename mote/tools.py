"""The whole tool surface: bash, read, edit, mcp. Descriptions are short on purpose;
every word here is paid for on every request."""
import base64
import contextlib
import fcntl
import itertools
import os
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import home, mcp, secrets
from .home import HOME


def _schema(name, description, required, **props):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props, "required": required}}


READ_LINES = 300
S, I, O = {"type": "string"}, {"type": "integer"}, {"type": "object"}

SCHEMAS = [
    _schema("bash", "Run a shell command. The working directory persists between calls. "
            "Long output is cut in the middle for you, and `mote result` prints all of it. "
            "A command that runs long goes on in the background, and its result comes to you when it ends. "
            "Start one that never ends (a server) as `command > file 2>&1 &`. "
            "Calls in one reply run at the same time: chain dependent commands with &&.",
            ["cmd"], cmd=S),
    _schema("read", f"Read a text file ({READ_LINES} lines from `offset` unless `limit` is given) or view an image.",
            ["path"], path=S, offset={**I, "description": "first line, 1-based"}, limit=I),
    _schema("edit", "Replace `old`, which must occur exactly once, with `new`. "
            "Without `old`, write `new` as the whole file.",
            ["path", "new"], path=S, old=S, new=S),
    _schema("mcp", "Use a connector. With only `server`, list its tools. "
            "With `tool` and `args`, call one.",
            [], server=S, tool=S, args=O),
]

def schemas(cfg):
    """The tools of a new session. `mcp` is sent only when a server is named in mcp.json: a schema is paid for in every
    request, used or not. A session keeps the tools it began with, as it keeps its prompt: a change in the middle is a
    cache miss, and the server refuses the thoughts from before it. A server named later is reached with `mote mcp`
    in the shell until the next session."""
    return [s for s in SCHEMAS if s["name"] in cfg["tools"] and (s["name"] != "mcp" or mcp.specs())]


MOST = 500_000  # the most characters of one Markdown file of the home: 500 pages of 1,000

IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".gif": "image/gif", ".webp": "image/webp"}


_markers = itertools.count(1)  # shared by the parallel calls of a batch, so no two commands write to one marker
_procs = set()  # shell commands of a parallel batch, killed by the main thread on Ctrl-C
_starting = threading.Lock()  # held to start a command and to end a batch: after Ctrl-C none starts
_interrupted = threading.Event()
# One stdio pipe and one inbox per server: two requests at once could take each other's replies.
_mcp = threading.Lock()

MAGIC = {"image/png": b"\x89PNG", "image/jpeg": b"\xff\xd8", "image/gif": b"GIF8", "image/webp": b"RIFF"}


@dataclass
class Ctx:
    cwd: str
    cfg: dict
    vault: object = field(default_factory=secrets.Secrets)
    session: str = ""  # the session file; shell commands get it as MOTE_SESSION, for `mote state`
    later: object = None  # the agent's: takes a command that went on in the background, and a function that waits for its result


def cut(text, cap, rest):
    """The head and the tail of a long text, and `rest`, which says where all of it is."""
    if len(text) <= cap:
        return text
    head, tail = cap * 2 // 5, cap * 3 // 5
    return f"{text[:head]}\n[... {len(text) - cap} chars cut. {rest} ...]\n{text[-tail:]}"


def _path(p, ctx):
    return (Path(ctx.cwd) / os.path.expanduser(p)).resolve()


LATER = ("[{secs}s and it still runs, in the background now, as pid {pid}. When it ends, its output and exit code come to "
         "you as a message in this turn. Tell the user what you wait for, then go on with other work. Do not poll or sleep "
         "for it: when nothing else is left, end your reply with no tool call, and the turn waits for the result. "
         "To stop it: kill -- -{pid}. A server or anything else that never ends on its own would hold the turn for ever: "
         "stop it and start it again as `command > file 2>&1 &`]")


# With an agent that takes it (`ctx.later`), a command goes on in the background after `background_after` seconds, and
# its result comes to the turn when it ends: a `timeout` from a model that knew the old schema changes nothing. With no
# agent (the calendar) the command is killed at `timeout`.
def bash(ctx, cmd, timeout=None):
    moved = ""
    while not os.path.isdir(ctx.cwd):  # the folder we were in was deleted
        ctx.cwd, moved = os.path.dirname(ctx.cwd), "\n[the working directory no longer exists; now in its parent]"
    marker = home.tmp() / f"cwd-{os.getpid()}-{next(_markers)}"  # one per command: one in the background still writes its own
    # The command travels in a variable and is eval'd, so nothing in it (an unclosed heredoc, say)
    # can swallow the lines that record where the shell ended up.
    # Keep the temporary path out of the process list too. A search for a user id in that path matched every shell.
    runner = ('__c=$MOTE_CMD; readonly __mote_cwd=$MOTE_CWD; unset MOTE_CMD MOTE_CWD; eval "$__c"\n'
              '__s=$?; pwd -P > "$__mote_cwd" 2>/dev/null; exit $__s')
    env = {**ctx.vault.env(cmd), **({"MOTE_SESSIONS": str(home.sessions())} if os.environ.get("MOTE_SESSIONS") else {})}  # a child may start elsewhere
    with _starting:
        if _interrupted.is_set():
            return "Interrupted by the user.", True
        proc = subprocess.Popen(["/bin/bash", "-c", runner], cwd=ctx.cwd, stdin=subprocess.DEVNULL,
                                env={**env, "MOTE_CMD": cmd, "MOTE_CWD": str(marker), "MOTE_SESSION": ctx.session},
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", start_new_session=True)
        _procs.add(proc)
    note = ""
    try:
        out, _ = proc.communicate(timeout=(ctx.later and ctx.cfg["background_after"]) or timeout or None)
        if proc.returncode:
            note = f"\n[exit {proc.returncode}]"
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as e:
        if isinstance(e, subprocess.TimeoutExpired) and ctx.later:
            early = (e.stdout or b"").decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")  # as text=True reads

            def finish():  # in a thread of the agent, until the command ends
                rest = proc.communicate()[0][len(early):].rstrip()
                marker.unlink(missing_ok=True)
                return ctx.vault.scrub(f"[`{cmd[:200]}` (pid {proc.pid}) ended with exit {proc.returncode}. Its output "  # not through run(), which masks the rest
                                       f"after what you saw:]\n{rest or '(none)'}")
            ctx.later(proc, finish)
            said = [early.rstrip(), LATER.format(secs=ctx.cfg["background_after"], pid=proc.pid)]
            return "\n".join(filter(None, said)), False
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        if isinstance(e, KeyboardInterrupt):
            raise
        note = f"\n[timed out after {timeout}s]"
    finally:
        _procs.discard(proc)
    if marker.exists():
        ctx.cwd = marker.read_text().strip() or ctx.cwd
        marker.unlink()
    return out.rstrip() + note + moved or "(no output)", bool(note)


def read(ctx, path, offset=1, limit=READ_LINES):
    p = _path(path, ctx)
    if p.name.endswith(".env") and HOME in p.parents:
        return secrets.masked(p), False
    kind = IMAGES.get(p.suffix.lower())
    if kind:
        data = p.read_bytes()
        if len(data) > 4_500_000:
            return "Image is over 4.5 MB. Shrink it first (sips -Z 1600 on macOS).", True
        if not data.startswith(MAGIC[kind]):
            return f"{p.name} is not a valid {kind.split('/')[1]} file.", True
        return [{"type": "image", "source": {"type": "base64", "media_type": kind,
                                             "data": base64.b64encode(data).decode()}}], False
    lines = ctx.vault.scrub(p.read_text(errors="replace")).splitlines()
    start = max(offset, 1) - 1
    if lines and start >= len(lines):
        return f"offset {offset} is past the end; the file has {len(lines)} lines.", True
    chunk, size = [], 0
    for line in lines[start:start + limit]:  # stop at the size budget on a line boundary, so paging loses nothing
        if chunk and size + len(line) + 1 > ctx.cfg["output_cap"]:
            break
        size += len(line) + bool(chunk)  # the size of the text as it is returned: a newline between lines, none after the last
        chunk.append(line)
    text = "\n".join(chunk)
    if len(chunk) < len(lines):
        text += f"\n[lines {start + 1}-{start + len(chunk)} of {len(lines)}]"
    return text or "(empty file)", False


def edit(ctx, path, new, old=None):
    p = _path(path, ctx)
    if not old:
        p.parent.mkdir(parents=True, exist_ok=True)
    folder = os.open(p.parent, os.O_RDONLY)  # two runs may edit one file; a lock on the file would go with it in os.replace
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        text = p.read_text() if old or p.exists() else ""
        if old:
            count = text.count(old)
            if count != 1:
                return f"`old` occurs {count} times in {p.name}; it must occur exactly once.", True
            new = text.replace(old, new)
        tmp = Path(f"{p}.new")
        tmp.write_text(new)
        if p.name.endswith(".env"):
            tmp.chmod(0o600)
        elif p.exists():
            tmp.chmod(p.stat().st_mode)
        os.replace(tmp, p)  # a reader never sees half a file
    finally:
        os.close(folder)
    if p.suffix == ".md" and HOME / "skills" in p.parents:
        def over(body):  # more than one default read gives, counted as read counts it
            lines = body.splitlines()
            return len("\n".join(lines)) > ctx.cfg["output_cap"] or len(lines) > READ_LINES
        if over(new) and (not over(text) or len(new) > len(text)):  # said when a file passes one read or grows past it, not for each edit of a long one
            return f"ok. {p.name} exceeds one read. Move a topic to a nearby file and link it from SKILL.md.", False
    if p.suffix == ".md" and HOME in p.parents and len(new) > MOST:
        return f"ok. {p.name} is now {len(new):,} characters, over the {MOST:,} of one file: move a part into a file of its own.", False
    return "ok", False


def run(name, args, ctx):
    """Execute one tool call. Returns (content, is_error); never raises on bad input."""
    out, err = _run(name, args, ctx)
    return ctx.vault.scrub(out), err


def batch(calls, ctx, before):
    """Run the (name, args) calls of one reply; yields their results in call order. Independent calls
    run at once. A batch with an edit runs as the model wrote it, as a later call may depend on it."""
    _interrupted.clear()
    if len(calls) < 2 or not ctx.cfg.get("parallel", True) or any(n == "edit" for n, _ in calls):
        for n, a in calls:
            before(n, a)
            yield run(n, a, ctx)
        return
    for n, a in calls:
        before(n, a)
    views = [replace(ctx) for _ in calls]  # every call starts in the batch's folder
    pool = ThreadPoolExecutor(min(8, len(calls)))
    futures = [pool.submit(run, n, a, v) for (n, a), v in zip(calls, views)]
    try:
        wait(futures)
    except KeyboardInterrupt:
        with _starting:  # a worker is either before its start, and now won't, or its command is in _procs
            _interrupted.set()
            for proc in list(_procs):
                with contextlib.suppress(ProcessLookupError):  # it may have ended meanwhile
                    os.killpg(proc.pid, signal.SIGKILL)
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    ctx.cwd = next((v.cwd for (n, _), v in reversed(list(zip(calls, views))) if n == "bash"), ctx.cwd)
    yield from (f.result() if not f.exception() else (f"{type(f.exception()).__name__}: {f.exception()}", True)
                for f in futures)


def _run(name, args, ctx):
    try:
        if name not in ctx.cfg.get("tools", ("bash", "read", "edit", "mcp")) or not isinstance(args, dict):  # a tool the home does not give is not run, whatever the model writes
            return f"Unknown tool or malformed call: {name}.", True
        if name == "bash":
            return bash(ctx, str(args["cmd"]), int(args.get("timeout") or 0))
        if name == "read":
            return read(ctx, str(args["path"]), int(args.get("offset") or 1), int(args.get("limit") or READ_LINES))
        if name == "edit":
            old = args.get("old")
            return edit(ctx, str(args["path"]), str(args["new"]), None if old is None else str(old))
        server, tool, call_args = args.get("server"), args.get("tool"), args.get("args")
        if not all(isinstance(v, (str, type(None))) for v in (server, tool)) or not isinstance(call_args, (dict, type(None))):
            return "`server` and `tool` are strings and `args` is an object.", True
        with _mcp:
            text, err = mcp.use(server, tool, call_args)
        return text, err
    except KeyError as e:
        return f"Missing argument {e}.", True
    except Exception as e:  # a bad call is the model's problem to fix, never a crash
        return f"{type(e).__name__}: {e}", True


def summary(name, args):
    """One line shown to the user for a tool call."""
    if name == "mcp":
        text = " ".join(str(args.get(k)) for k in ("server", "tool") if args.get(k))
    else:
        text = str(args.get("cmd") or args.get("path") or "")
    text = " ".join(text.split())
    return f"{name} {text[:110]}{'…' if len(text) > 110 else ''}"
