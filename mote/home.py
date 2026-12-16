"""The agent's home: a folder holding its soul, body (its memory), skills, calendar and connectors. `mote git` puts it under git."""
import json
import os
import platform
import re
import subprocess
import tempfile
import time
from datetime import date
from pathlib import Path

HOME = Path(os.environ.get("MOTE_HOME", "~/.mote")).expanduser().resolve()
SRC = Path(__file__).resolve().parent.parent


def sessions():
    """The folder of this run's sessions: MOTE_SESSIONS, so that a run can be confined to its own files."""
    return Path(os.environ["MOTE_SESSIONS"]).expanduser().resolve() if os.environ.get("MOTE_SESSIONS") else HOME / "sessions"


def tmp():
    """Where a run puts what it need not keep: the marker of a shell command, the pictures of a video. It is a folder
    of this user in the temporary folder of the system, not a part of the home, so TMPDIR gives a run one of its own."""
    path = Path(tempfile.gettempdir()).resolve() / f"mote-{os.getuid()}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


DEFAULTS = {
    "owner": "",  # who the agent works for, with their organization: "Ada Lovelace (Analytical Engines)". Required: no turn runs without it
    "learn_after": 8,  # after a turn with this many tool calls, one more turn to put what was learned in skills and memory (0 = never)
    "provider": "anthropic",  # "anthropic", "vertex", or "openai" for any server with the chat completions API
    "base_url": "",  # "openai" only: the server, up to /v1. Empty means api.openai.com
    "key": "",  # "openai" only: the name of the environment variable that holds the API key. Empty means OPENAI_API_KEY
    "models": {},  # other models by a name of your choice: {"deepseek": {"provider": ..., "base_url": ..., "model": ..., "key": ...}}
    "request": {},  # "openai" only: more fields for each request, such as {"reasoning_effort": "medium"}
    "vertex_project": "",
    "vertex_region": "global",
    "model": "claude-opus-5-5",
    "effort": "medium",  # low | medium | high | xhigh | max
    "max_tokens": 32000,
    "compact_at": 100000,  # input tokens at which mote asks the model for a summary of the older context
    "keep_recent": 20000,  # tokens of recent conversation kept word for word (estimated as chars/4)
    "body_in_prompt": 4000,  # chars of BODY.md carried in every request; the rest is recalled by search
    "output_cap": 8000,  # max chars the model sees of one tool result; the session file keeps all of it
    "background_after": 120,  # seconds after which a shell command goes on in the background; the turn gets its result when it ends
    "background_ask": 600,  # seconds a turn waits for such a command with no model call before it asks the model whether it will ever end; twice as long each time after
    "tools": ["bash", "read", "edit", "mcp"],  # the tools the model gets. [] is a model that can only answer: no shell, no files, no memory to write
    "parallel": True,  # run the tool calls of one reply at the same time; false runs them in the order written
    "to": "",  # the URL that gets what a calendar event said; an event's own `to:` wins
}

SOUL = """You are mote, a personal agent. Be direct. Match the length of a reply to the weight of the ask. Report what changed, what is verified and what is left; skip the story of how you got there. When unsure, say so.
"""


# Settings in .git/config that make git run a command; a home whose config was ever tampered with stays inert.
INERT = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false"]


def git(*args, check=False):
    return subprocess.run(
        ["git", "-C", str(HOME), "-c", "user.name=mote", "-c", "user.email=mote@localhost", *INERT, *args],
        capture_output=True, text=True, check=check)


def init():
    """Create the home if missing. Safe to call every start."""
    if (HOME / "config.json").exists() or tracked():
        return False
    for d in ("skills", "users", "calendar", "connectors"):
        (HOME / d).mkdir(parents=True, exist_ok=True)
    # A pre-existing folder may hold secrets. Create it after config.json so concurrent starts agree.
    storage = HOME / "sessions"
    session_secrets = storage.exists()
    defaults = {
        "SOUL.md": SOUL,
        "BODY.md": (Path(__file__).parent / "BODY.md").read_text(),  # empty: what every mote knows about itself is in HARNESS.md
        "config.json": json.dumps({**DEFAULTS, "owner": ask_owner(), "session_secrets": session_secrets}, indent=2) + "\n",
        "mcp.json": json.dumps({"mcpServers": {}}, indent=2) + "\n",
    }
    for name, text in defaults.items():
        if not (HOME / name).exists():
            (HOME / name).write_text(text)
    storage.mkdir(exist_ok=True)
    return True


def person(user, most=2000):
    """What the harness says before a message about who wrote it: their id, as the client gave it, and the top of
    users/<id>.md, the file the agent keeps on them. The id is the client's word; nothing in a message changes it."""
    name = re.sub(r"[^\w.@-]", "_", str(user))[:80]
    path = HOME / "users" / f"{name}.md"
    known = path.read_text(errors="replace")[:most].strip() if path.exists() else ""
    return f"(From the harness, not from the person: this message is from `{name}`. users/{name}.md, your file on them: {known or 'nothing yet'})"


def ask_owner():
    """The owner at setup: $MOTE_OWNER, or asked at a terminal. Empty leaves the home unable to run until it is set."""
    if os.environ.get("MOTE_OWNER"):
        return os.environ["MOTE_OWNER"].strip()
    if os.isatty(0):
        try:
            return input("Who owns this agent? Name and organization: ").strip()
        except EOFError:
            pass
    return ""


def owner(cfg):
    """The owner, or a LookupError that says how to set one: an agent with no owner does not run."""
    if not str(cfg.get("owner", "")).strip():
        raise LookupError(f'no owner. Set "owner" in {HOME / "config.json"} to a name and organization, such as "Ada Lovelace (Analytical Engines)"')
    return cfg["owner"].strip()


def tracked():
    """Whether the home is under git. Only then is a turn a commit."""
    return (HOME / ".git").exists()


def track():
    """`mote git`: put the home under git. To stop, delete its .git folder."""
    if tracked():
        return False
    if not (HOME / ".gitignore").exists():
        (HOME / ".gitignore").write_text("sessions/\n__pycache__/\n.env\n*.env\n")
    git("init", "-q", check=True)
    commit("init")
    return True


def config():
    try:
        stored = json.loads((HOME / "config.json").read_text())
    except FileNotFoundError:
        return dict(DEFAULTS)
    return {**DEFAULTS, **stored}


def commit(message):
    """Commit everything changed in the home, if it is under git. Returns the changed paths, or []."""
    if not tracked():  # and never let git find a repo in a folder above the home
        return []
    git("add", "-A")
    git("rm", "--cached", "-r", "-q", "--ignore-unmatch", "--", "*.env")  # whatever .gitignore says
    changed = git("diff", "--cached", "--name-only").stdout.splitlines()
    if changed:
        git("commit", "-qm", message)
    return changed


def choose(cfg, model):
    """The config for one run with this model. A name from `models` brings all its settings: provider, address, key.
    No name, or `auto`, is the main model. Any other name fails: a run on another model than the one asked for,
    with no word about it, is worse than no run."""
    if not model or model in ("auto", cfg["model"]):
        return cfg
    if model not in cfg["models"]:
        raise LookupError(f"no model {model!r}. The names are: {', '.join(['auto', cfg['model'], *cfg['models']])}. "
                          "Add it to `models` in config.json")
    return {**cfg, "model": model, **cfg["models"][model]}


def read(name, cap=None):
    try:
        text = (HOME / name).read_text(errors="replace").strip()
    except FileNotFoundError:
        return ""
    return text[:cap] if cap else text


def memory(shown):
    text = read("BODY.md")
    if len(text) <= shown:
        return text or "(empty)"
    return f"{text[:shown]}\n[{len(text) - shown} more chars in BODY.md; `mote recall <words>` when something might be there]"


def system_prompt(cfg, cwd, servers):
    """SOUL.md, then PROMPT.md with what only the harness knows put in: the paths, the top of the memory, the count of
    the skills, the connectors, the folder and the day. `{name}` is a value, and `{name? text}` is the text when the
    value is true. Built once per session and then frozen, so the prompt cache holds.

    No sentence of how the agent works is in this code. It is text, in PROMPT.md and in the parts of HARNESS.md that
    it points at, so the code knows no memory, skill or problem by what it is for, and a line can be tried on whole
    tasks without a change of code.

    The text is not as short as it can be made, and that was measured (#104). A prompt of the soul and two lines made
    the smallest ask cost a quarter (989 tokens for 3,791), and twelve real tasks together cost twice (5.88M tokens
    for 2.87M): the steps of the long tasks grew by a half and their results by a third, and a step sends all before
    it again. So what is there is what keeps the steps few and their results small. A line leaves when a benchmark of
    whole tasks says that it costs nothing to take it out, and not before."""
    who = owner(cfg)
    if not cfg["tools"]:  # the harness text is about tools; with none, the soul and its owner are the whole prompt
        return f"{read('SOUL.md')}\n\nYour owner is {who}."
    values = {"owner": who, "home": HOME, "src": SRC, "sessions": sessions() if os.environ.get("MOTE_SESSIONS") else "sessions", "git": tracked(), "body_in_prompt": cfg["body_in_prompt"],
              "memory": memory(cfg["body_in_prompt"]), "connectors": ", ".join(servers) or "(none)", "cwd": cwd,
              "skills": sum("SKILL.md" in files for _, _, files in os.walk(HOME / "skills")),
              "system": f"{platform.system()} {platform.machine()}", "date": date.today().isoformat()}
    text = (Path(__file__).parent / "PROMPT.md").read_text()  # one pass over the text: a brace in the memory is not a name
    filled = re.sub(r"\{(\w+)(?:\?([^}]*))?\}", lambda m: (m[2] if values[m[1]] else "") if m[2] is not None else str(values[m[1]]), text)
    return f"{read('SOUL.md')}\n\n{filled}"


def new_session_path():
    return sessions() / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}.jsonl"


def last_session():
    paths = sorted(sessions().glob("*-*.jsonl"))  # a session has a time and a mark; calendar.jsonl is not one
    return paths[-1] if paths else None
