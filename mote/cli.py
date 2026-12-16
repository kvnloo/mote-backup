"""mote            chat
mote "do this"  run one prompt and exit (stdin is appended if piped)
mote -c         continue the last session
mote --json     for a client: prompts in and events out, as JSON lines (see README);
                {"type": "message", "id": ..., "text": ...} reaches the turn that runs, after its next tool calls

mote calendar        past and next events of the calendar (files in calendar/)
mote calendar run     run the events that are due, then exit; cron or a client calls this each minute
mote serve [[host:]port]   answer OpenAI chat completions requests with the agent (needs MOTE_KEY)

mote state                   the state of the last session, as JSON: what the agent does now, its plan
mote state plan <text>       (for the agent) keep a plan for this session; `display <json>` sets what a client shows,
                             and `diff <json>` changes only the keys it names

mote usage [days]            what was used, counted from the sessions: turns, model calls, tokens, and how often
                             each tool, each mote command and each MCP server (all time, or the last days)

mote sessions                the sessions with people: who, how long each has been quiet, who spoke last; and the runs in a turn now, by id
mote sessions say <who> <text>  write to a session without being asked: an old one, a new one by a new name, or a run in a turn, by its id

mote git        put the home under git: from then on every turn is one commit, to read or revert with git
mote mcp [server [tool [json-args]]]   list or call connectors without spending tokens
mote recall <words>          the lines that best match, in the Markdown of the home: memory, skills and what else it keeps
mote fetch <url>             a web page as plain text
mote result <at>             all of a tool result that was cut for the model
mote secret                  list which folders hold which secrets (names only)
mote secret <folder> <NAME>  store one; you are prompted, so it never passes through the model
mote home       print the home directory
"""
import argparse
import getpass
import json
import os
import queue
import select
import signal
import sys
import threading

from . import home, mcp, providers, secrets, state
from .recall import recall


def is_command(argv):
    """`mote git` is a command; `mote git push fails, why?` is a prompt. None: no command has that name."""
    n = len(argv) - 1
    return {"home": n == 0,
            "secret": n in (0, 2), "mcp": True, "recall": n >= 1, "fetch": n == 1, "result": n == 1 and argv[1].replace(".", "").isdigit(), "git": n == 0, "state": n == 0 or argv[1] in (*state.OWN, "diff"),
            "calendar": n == 0 or argv[1:] == ["run"], "usage": n == 0 or n == 1 and argv[1].isdigit(), "sessions": n == 0 or n >= 3 and argv[1] == "say",
            "serve": n == 0 or n == 1 and argv[1].rpartition(":")[2].isdigit()}.get(argv[0])


def manage(cmd, rest):
    if cmd == "home":
        print(home.HOME)
    elif cmd == "recall":
        print(recall(" ".join(rest)))
    elif cmd == "fetch":
        from .fetch import fetch
        try:
            print(fetch(rest[0]))
        except Exception as e:  # no network, a bad address, an HTTP error
            print(f"could not fetch {rest[0]}: {e}", file=sys.stderr)
            return 1
    elif cmd == "result":  # all of a tool result that the model saw cut: the line at that byte of its session file
        at, _, block = rest[0].partition(".")
        with open(os.environ.get("MOTE_SESSION") or home.last_session(), "rb") as f:
            f.seek(int(at))
            found = json.loads(f.readline())["content"][int(block or 0)]
        print(found.get("content") or found.get("text"))
    elif cmd == "state":
        if os.environ.get("MOTE_SESSION") and not rest:  # for the agent, in its shell: the state of its own session
            print(json.dumps(state.read(os.environ["MOTE_SESSION"]), indent=2))
            return 0
        if not rest:  # for a person: the newest state there is
            newest = max(home.sessions().glob("*.state.json"), key=lambda p: p.stat().st_mtime, default=None)
            print(json.dumps(json.loads(newest.read_text()), indent=2) if newest else "{}")
            return 0
        session, value = os.environ.get("MOTE_SESSION"), " ".join(rest[1:])
        if not session:
            print("mote state plan|display|diff works in a shell command of the agent, where MOTE_SESSION names its session", file=sys.stderr)
            return 1
        if rest[0] in ("display", "diff"):
            try:
                value = json.loads(value)
            except ValueError:
                pass  # plain text is a display too
        if rest[0] == "diff":  # only what is different in the display: the patch of state.merge
            if not isinstance(value, dict):
                print("mote state diff takes a JSON object: a key replaces its value, null removes it, the rest stays", file=sys.stderr)
                return 1
            state.change(session, {"display": value})
            print("display changed")
            return 0
        state.change(session, {rest[0]: value or None}, replace=rest[:1])  # a new display has no key of the old one
        print(f"{rest[0]} {'set' if value else 'cleared'}")
    elif cmd == "sessions":
        from . import serve
        print(serve.say(rest[1], " ".join(rest[2:])) if rest else serve.sessions())
    elif cmd == "usage":
        from .usage import usage
        print(json.dumps(usage(int(rest[0]) if rest else 0), indent=2))
    elif cmd == "calendar":
        from . import calendar
        if not rest:
            print(calendar.listing())
            return 0
        try:
            return calendar.run_due()
        finally:
            mcp.close_all()
    elif cmd == "serve":
        from .serve import serve
        try:
            serve(*rest)
        finally:
            mcp.close_all()
    elif cmd == "git":
        print(f"{home.HOME} is now under git: every turn is one commit" if home.track() else f"{home.HOME} is already under git")
    elif cmd == "secret":
        if len(rest) == 2:
            try:
                path = secrets.store(rest[0], rest[1], getpass.getpass(f"{rest[1]}: "))
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
            print(f"saved in {path}")
        else:
            for f in sorted(secrets.files()):
                print(f"{f.relative_to(home.HOME)}: {', '.join(secrets.parse(f)) or '(empty)'}")
    elif cmd == "mcp":
        name, tool = (rest + [None, None])[:2]
        try:
            args = json.loads(rest[2]) if len(rest) > 2 else {}  # read only for a call: a listing returns first
        except ValueError as e:
            args = e
        if not isinstance(args, dict):
            print(f"mote mcp: the arguments are not one JSON object ({args if isinstance(args, ValueError) else type(args).__name__}). Put them in quotes: mote mcp <server> <tool> '{{\"key\": 1}}'", file=sys.stderr)
            return 1
        text, err = mcp.use(name, tool, args)
        print(text)
        mcp.close_all()
        return 1 if err else 0
    return 0


def run_turn(agent, text, images=(), result=""):
    try:
        used = agent.turn(text, images=images, result=result)
        agent.note(f"  {agent.report(used)} · {agent.timing()}")
        return 0
    except (KeyboardInterrupt, EOFError):
        agent.note("\n  interrupted")
    except providers.AuthError as e:
        agent.note(f"  not signed in to the model provider: {e.message}")
    except providers.RateLimited:
        agent.note("  rate limited after retries; wait a moment and send again")
    except providers.StatusError as e:
        agent.note(f"  API error {e.status}: {e.message}")
    except providers.Unreachable as e:
        agent.note(f"  could not reach the model provider: {e.message}")
    return 1


def stream(agent, lines=None, out=None):
    """--json: one chat for a client. Each line on stdin is {"type": "prompt", "text": ...}, {"type": "stop"},
    {"type": "message", "id": ..., "text": ...} (for the running turn) or {"type": "state", "patch": {"client": ...}};
    each line on stdout is one event: a piece of text, a note, or a patch of the state. Nothing ever waits for an answer,
    and a turn is over when the state is "idle": its patch has why it stopped and the usage."""
    out = out or (lambda event: print(json.dumps(event), flush=True))
    prompts, busy = queue.Queue(), threading.Event()

    def read():
        for line in lines or sys.stdin:
            try:
                m = json.loads(line)
                kind = m.get("type")
                pictures = [providers.image(url) for url in m.get("images") or []] if kind == "prompt" else []
            except (ValueError, AttributeError, TypeError):
                kind = None
            if kind == "prompt":
                agent.user = m.get("user") or agent.user  # who wrote this prompt, when the client says
                prompts.put((str(m.get("text", "")), pictures))
            elif kind == "message":
                agent.message(m.get("id"), str(m.get("text", "")))  # taken, or left, in an event with the same id
            elif kind == "stop":
                if busy.is_set():
                    os.kill(os.getpid(), signal.SIGINT)  # a real Ctrl-C: it also wakes a wait on a shell command
            elif kind == "state" and state.owned(m.get("patch")):
                agent._state(**m["patch"])  # the client's own part; the model is told with the next prompt
            elif line.strip():
                out({"type": "error", "message": "expected a JSON line with type prompt, message, stop or state"})
        prompts.put(None)

    agent.sink = out
    out({"type": "session", "id": agent.path.stem, "model": agent.cfg["model"]})
    threading.Thread(target=read, daemon=True).start()
    while True:
        try:
            prompt = prompts.get()
            if prompt is None:
                break
            busy.set()
            run_turn(agent, *prompt)
        except KeyboardInterrupt:  # a stop that came just as the turn ended
            pass
        finally:
            busy.clear()


def repl(agent):
    try:
        import readline  # noqa: F401  (line editing and history)
    except ImportError:
        pass
    agent.note(f"mote · {agent.cfg['model']} · {agent.cfg['effort']} · /new /cost /exit")
    while True:
        try:
            text = input("\n› ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text in ("/exit", "/quit"):
            break
        if text == "/new":
            agent = type(agent)(agent.cfg)
        elif text == "/cost":
            agent.note(f"  session: {agent.report(agent.total)}")
        else:
            run_turn(agent, text)
    if agent.total:
        agent.note(f"session: {agent.report(agent.total)}")


def main():
    argv = sys.argv[1:]
    created = home.init()
    if argv and argv[0] in home.config().get("plugins", ()):  # a plugin: `mote telegram` runs plugins/telegram.py of the home when "plugins" in config.json names it
        os.execv(sys.executable, [sys.executable, str(home.HOME / "plugins" / f"{argv[0]}.py"), *argv[1:]])
    fits, helped = is_command(argv) if argv else None, argv[1:2] in (["-h"], ["--help"])
    if fits is not None and helped or fits is False and (len(argv) == 1 or "MOTE_SESSION" in os.environ):  # typed wrong, asks no model: a name alone, or in the agent's shell, where a task is quoted
        text = "\n".join(("mote " + e).rstrip() for e in (__doc__ or "").split("\nmote ") if e.split()[:1] == argv[:1])  # the command's lines of the help
        print(text if helped else f"{text}\na prompt that starts with the name of a command goes after --: mote -- <prompt>", file=sys.stdout if helped else sys.stderr)
        sys.exit(0 if helped else 1)
    if fits:
        sys.exit(manage(argv[0], argv[1:]))

    p = argparse.ArgumentParser(prog="mote", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("prompt", nargs="*")
    p.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the last session")
    p.add_argument("-m", "--model")
    p.add_argument("-e", "--effort")
    p.add_argument("--json", action="store_true", help="talk to a client: JSON lines in on stdin, events out on stdout")
    p.add_argument("--session", help="continue the session with this id")
    p.add_argument("--user", help="who writes, by the id the client knows them by: what users/<id>.md says of them goes with their message")
    p.add_argument("--tools", help='fewer tools for this run, of the ones the home gives: "bash,mcp", or "" for none')
    a = p.parse_args(argv)

    from .agent import Agent  # the commands above never need the loop
    try:
        cfg = {**home.choose(home.config(), a.model), **({"effort": a.effort} if a.effort else {})}
        cfg["tools"] = [t for t in cfg["tools"] if a.tools is None or t in a.tools.split(",")]
        home.owner(cfg)
    except LookupError as e:
        sys.exit(f"mote: {e.args[0]}")
    if created:
        print(f"Created {home.HOME}. Edit SOUL.md and config.json there.", file=sys.stderr)

    resume = home.sessions() / f"{a.session}.jsonl" if a.session else home.last_session() if a.cont else None
    if a.session and not resume.exists():
        sys.exit(f"no session {a.session}")
    if a.json:
        agent = Agent(cfg, resume=resume)
        agent.user = a.user
        try:
            stream(agent)
        finally:
            mcp.close_all()
        return

    prompt = " ".join(a.prompt)
    # Piped input is appended. With a prompt already given, don't wait on a stdin that has
    # nothing to say (cron and other launchers often leave one open forever).
    if not sys.stdin.isatty() and (not prompt or select.select([sys.stdin], [], [], 0.3)[0]):
        prompt = (prompt + "\n\n" + sys.stdin.read()).strip()
    interactive = sys.stdin.isatty() and not prompt
    agent = Agent(cfg, resume=resume)
    agent.user = a.user
    try:
        if interactive:
            repl(agent)
        elif prompt:
            sys.exit(run_turn(agent, prompt))
        else:
            p.print_help()
    finally:
        mcp.close_all()


if __name__ == "__main__":
    main()
