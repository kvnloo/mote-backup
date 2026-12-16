"""Secrets live beside the knowledge that uses them.

    ~/.mote/.env                      for every task
    ~/.mote/skills/github/.env        beside the skill that uses them; a deeper folder wins over one above it
    ~/.mote/connectors/github.env     given to the server `github` when it starts, and to nothing else

Each `.env` outside session storage becomes environment variables for shell commands. The model works with names
($GITHUB_TOKEN); values are masked in everything it reads and never reach the transcript.
"""
import os
import re
import time
from pathlib import Path

from .home import HOME, config

PROVIDER = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "MOTE_KEY")  # the harness's own credentials stay with the harness
SENSITIVE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.I)


def harness():
    """The names of the harness's own credentials: the fixed ones, and each key that config.json names."""
    cfg = config()
    return {*PROVIDER, cfg["key"], *(m.get("key") for m in cfg["models"].values())}


def parse(path):
    found = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return found
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found[name.strip().removeprefix("export ").strip()] = value
    return found


_listed = {}  # folder: (its mtime, its folders, its .env files)


def _session_data():
    # Old homes can have secrets here. Only skip the folder when the home reserves it for session data.
    return HOME / "sessions" if config().get("session_secrets") is False else None


def files():
    """Every .env outside .git and session storage. A tool call asks up to three times, so a folder is listed again only when
    its mtime moved, and a scan is a stat of each folder: 5.5 ms became 0.4 ms. A listing is kept once its mtime is 2s
    old, so a file added in the same tick as the listing, on a clock that counts in seconds, is not missed."""
    found, todo = [], [HOME]
    skip = _session_data()  # a top-down walk never reaches the children of a skipped folder
    while todo:
        folder = todo.pop()
        if folder == skip:
            continue
        try:
            mtime = folder.stat().st_mtime_ns
            hit = _listed.get(folder)
            if not hit or hit[0] != mtime:
                with os.scandir(folder) as it:
                    entries = list(it)
                hit = (mtime, [Path(e.path) for e in entries if e.name != ".git" and e.is_dir(follow_symlinks=False)],
                       [Path(e.path) for e in entries if e.name.endswith(".env") and e.is_file()])
                if time.time_ns() - mtime > 2e9:
                    _listed[folder] = hit
        except OSError:  # gone, or not ours to read
            continue
        todo += hit[1]
        found += hit[2]
    return found


def for_connector(name):
    """A server is started with its own secrets file and nothing else."""
    return parse(HOME / "connectors" / f"{name}.env")


def store(folder, name, value):
    """Used by `mote secret`, so a credential can be saved without passing through the model."""
    path = (HOME / folder).resolve()
    path = path if path.name.endswith(".env") else path / ".env"
    if HOME != path and HOME not in path.parents:
        raise ValueError("secrets live inside the home")
    if (skip := _session_data()) and path.is_relative_to(skip):
        raise ValueError("choose a folder outside sessions for secrets")
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = [line for line in (path.read_text().splitlines() if path.exists() else [])
            if line.split("=", 1)[0].strip() != name]
    path.write_text("\n".join(kept + [f"{name}={value}"]) + "\n")
    path.chmod(0o600)
    return path


class Secrets:
    def held(self):
        """Every secret in a `.env` of the home. Deeper folders override shallower ones.
        Re-scanned each time, so a secret stored mid-session is there for the next command."""
        found = {}
        for f in sorted(files(), key=lambda p: len(p.parts)):
            if f.name == ".env":  # connectors/<name>.env belongs to that server, not to the shell
                found.update(parse(f))
        return found

    def env(self, cmd):
        """Environment for one shell command."""
        kept = harness()
        return {**{k: v for k, v in os.environ.items() if k not in kept}, **self.held()}

    def scrub(self, text):
        """Mask every secret value before text reaches the model: all of the home's, held or not,
        every pointer's output, and anything in the harness's own environment that looks like one."""
        if not isinstance(text, str):
            return text
        pairs = set()
        for f in files():
            pairs |= {(v, k) for k, v in parse(f).items() if len(v) >= 4}
        kept = harness()
        pairs |= {(v, k) for k, v in os.environ.items() if len(v) >= 8 and (k in kept or SENSITIVE.search(k))}
        for value, name in sorted(pairs, key=lambda p: -len(p[0])):
            text = text.replace(value, f"${name}")
        return text


def masked(path):
    """What reading a secrets file shows: the names, never the values."""
    names = parse(path)
    return "\n".join(f"{n}=(set; available to shell commands as ${n})" for n in names) or "(no secrets here)"
