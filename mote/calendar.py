"""The calendar: what the agent does at a time. One file per event in calendar/:

    ---
    when: 0 9 * * 1-5          five cron fields, or `every 15m` (h, d), or one time: 2026-12-01 09:00
    run: ./check-disk.sh       optional: a shell command, run in the home
    to: https://host/v1/...    optional: the URL that gets what the event said
    model: deepseek            optional: a name from `models` in config.json; so is any text setting, as `effort`
    ---
    The prompt. With `run`, the command's output is added, and no output means no model call.

`mote calendar run` runs what is due and exits; something outside (cron, launchd, a client) calls it each
minute. `mote calendar` shows the past and the next events. Times are local time."""
import fcntl
import json
import os
import re
import time
import urllib.request
from contextlib import nullcontext
from datetime import datetime, timedelta

from . import home, secrets, state, tools

DIR = home.HOME / "calendar"
RAN = home.HOME / "sessions" / "calendar"  # one empty file per event; its time is the event's last start
LOG = home.HOME / "sessions" / "calendar.jsonl"  # the past: one line per event that ran
SILENT = "[SILENT]"  # an answer with this in it is sent to nobody
UNITS = {"m": 1, "h": 60, "d": 1440}


def parse(path):
    """(keys, prompt) of one event file."""
    m = re.match(r"---\n(.*?)\n---\n?(.*)", text := path.read_text(errors="replace"), re.S)
    if not m:
        return {}, text.strip()
    pairs = (line.split(":", 1) for line in m.group(1).splitlines() if ":" in line and not line.startswith("#"))
    return {k.strip(): v.strip() for k, v in pairs}, m.group(2).strip()


def field(spec, low, high):
    """One cron field as a set of numbers: `*`, `5`, `1-5`, `*/15`, `0-30/10`, and lists of these."""
    out = set()
    for part in spec.split(","):
        span, _, step = part.partition("/")
        first, _, last = span.partition("-")
        start = low if first == "*" else int(first)
        end = high if first == "*" or (step and not last) else int(last or first)
        if not low <= start <= end <= high:
            raise ValueError(f"{part} is not in {low}-{high}")
        out.update(range(start, end + 1, int(step or 1)))
    return out


def following(when, after):
    """The first time of `when` that is later than `after`, or None. A bad `when` raises ValueError."""
    if m := re.fullmatch(r"every\s+(\d+)\s*([mhd])\w*", when):
        return after + timedelta(minutes=max(1, int(m[1])) * UNITS[m[2]])
    f = when.split()
    if len(f) != 5:
        at = datetime.fromisoformat(when)
        at = at.astimezone().replace(tzinfo=None) if at.tzinfo else at
        return at if at > after else None
    minute, hour, day, month, weekday = (field(s, a, b) for s, (a, b) in
                                         zip(f, ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))))
    weekday = {d % 7 for d in weekday}  # 0 and 7 are both Sunday

    def on(t):  # as cron does: with a day and a weekday both given, either one is enough
        a, b = t.day in day, (t.weekday() + 1) % 7 in weekday
        return (a or b) if f[2] != "*" and f[4] != "*" else (a and b)

    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(3000):  # more than eight years of days: enough for 29 February
        if t.month not in month or not on(t):
            t = (t + timedelta(days=1)).replace(hour=0, minute=0)
        elif t.hour not in hour:
            t = (t + timedelta(hours=1)).replace(minute=0)
        elif t.minute not in minute:
            t += timedelta(minutes=1)
        else:
            return t
    return None


def last(path):
    """When the event last started, or when its file was last written if that is later or it never ran.
    So times missed while nothing called `mote calendar run` are one run and not many."""
    times = [p.stat().st_mtime for p in (path, RAN / path.stem) if p.exists()]
    return datetime.fromtimestamp(max(times))


def events(now):
    """[(time of the next run or None, name, keys, prompt, problem)] for every event file."""
    out = []
    for path in DIR.glob("*.md"):
        keys, prompt = parse(path)
        try:
            out.append((following(keys["when"], last(path)), path.stem, keys, prompt, ""))
        except (KeyError, ValueError) as e:
            out.append((None, path.stem, keys, prompt, f"bad `when`: {e}"))
    return sorted(out, key=lambda e: (e[0] is None, e[0], e[1]))


def claim(now):
    """The event due longest, marked as started. The lock means two callers never start one event twice."""
    RAN.mkdir(parents=True, exist_ok=True)
    with (RAN / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for at, name, keys, prompt, _ in events(now):
            if at and at <= now:
                running = nullcontext()
                if keys.get("overlap") == "wait":
                    running = (RAN / name).open("a")
                    try:
                        fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        running.close()
                        continue  # leave it due and take another event
                else:
                    (RAN / name).touch()
                os.utime(RAN / name, (now.timestamp(), now.timestamp()))
                return name, keys, prompt, running
    return None


def due(now, admit=None):
    """Hold an optional per-event lock through the run and its delivery."""
    while (admit is None or admit()) and (event := claim(now or datetime.now())):
        name, keys, prompt, running = event
        with running:
            yield name, keys, prompt


def perform(name, keys, prompt, provider=None):
    """Do one event. Returns (ok, what it said, session id or "")."""
    from .agent import Agent
    from .cli import run_turn
    cfg = home.choose(home.config(), keys.get("model"))
    cfg.update({k: v for k, v in keys.items() if isinstance(home.DEFAULTS.get(k), str) and k != "model"})
    ok, said, session, command = True, "", "", keys.get("run")
    if command:
        ctx = tools.Ctx(cwd=str(home.HOME), cfg=cfg)
        said, failed = tools.run("bash", {"cmd": command, "timeout": int(keys.get("timeout") or 600)}, ctx)
        ok, said = not failed, "" if said == "(no output)" else said
    if ok and prompt and (said or not command):
        notes = []
        agent = Agent(cfg, provider=provider, stream=False)  # only the finished answer goes out
        agent.sink = lambda event: notes.append(event["text"]) if event["type"] == "note" else None
        if command:
            prompt += f"\n\nOutput of `{command}`:\n"
        ok = run_turn(agent, prompt, result=said) == 0
        stop = state.read(agent.path).get("stop")
        if ok and stop in ("refusal", "max_tokens"):  # the turn ended, and with no answer: nobody is there to see the note
            ok, notes = False, [f"the run ended on {stop}"]
        said, session = agent.answer if ok else (notes[-1] if notes else "the turn failed"), agent.path.stem
    elif said:  # no session to keep the result
        said = tools.cut(said, cfg["output_cap"], "The rest is not kept")
    return ok, "" if ok and SILENT in said else said.strip(), session


def post(url, name, text):
    """Send text to a URL as one user message, in the body of an OpenAI chat completions request.
    `mote serve` reads it, so the receiver can be another mote. Never follows a redirect."""
    from .providers.anthropic import NoRedirect
    body = {"model": "auto", "messages": [{"role": "user", "content": text}], "user": f"calendar/{name}"}
    headers = {"Content-Type": "application/json", "User-Agent": "mote"}
    held = secrets.parse(DIR / ".env")
    if "KEY" in held:  # `mote secret calendar KEY`
        headers["Authorization"] = f"Bearer {held['KEY']}"
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    urllib.request.build_opener(NoRedirect).open(request, timeout=120).close()


def run_due(now=None, provider=None, send=post, out=print, *, admit=None):
    """Run due events in order. Return 1 if a run or delivery failed, else 0.
    Before each claim attempt, an optional admit() can end this pass by returning false."""
    code = 0
    for name, keys, prompt in due(now, admit):
        started = time.time()
        try:
            ok, said, session = perform(name, keys, prompt, provider)
        except (Exception, SystemExit) as e:  # a bad setting in one event must not stop the others
            ok, said, session = False, f"{type(e).__name__}: {e}", ""
        line = {"event": name, "at": datetime.fromtimestamp(started).isoformat(" ", "minutes"), "ok": ok,
                "secs": round(time.time() - started, 1), "session": session, "said": said[:2000] if ok else said[-2000:]}
        url = keys.get("to") or home.config()["to"]
        url = url if ok else keys.get("fail") or url
        if url and said:
            try:
                send(url, name, said if ok else f"calendar/{name} failed: {said}")
                line["to"] = url
            except Exception as e:
                line["undelivered"] = f"{url}: {e}"
        line["ended"] = datetime.now().isoformat(" ", "seconds")
        with LOG.open("a") as f:
            f.write(json.dumps(line) + "\n")
        code |= not ok or "undelivered" in line
        out(show(line))
    return code


def show(line):
    state = "failed" if not line["ok"] else "said nothing" if not line["said"] else "ok"
    state += " (not delivered)" if "undelivered" in line else ""
    return f"{line['at']}  {line['event']}  {state}  {' '.join(line['said'].split())[:80]}".rstrip()


def listing(now=None, past=10):
    """The calendar as text: the last events that ran, then every event by the time of its next run."""
    now = now or datetime.now()
    lines = ["# past"]
    if LOG.exists():
        with LOG.open("rb") as f:
            f.seek(cut := max(0, LOG.stat().st_size - 64_000))
            rows = f.read().decode(errors="replace").splitlines()[1 if cut else 0:]  # after a cut, the first is a part
            lines += [show(json.loads(row)) for row in rows[-past:]]
    lines.append("# next")
    for at, name, keys, _, problem in events(now):
        when = "now" if at and at <= now else at.isoformat(" ", "minutes") if at else "never again"
        minutes = int((now - at).total_seconds() // 60) if at and at <= now else 0
        late = f"  {minutes}m late" if minutes else ""
        lines.append(f"{problem or when}  {name}  ({keys.get('when', 'no `when`')}){late}")
    return "\n".join(lines)
