"""Run each task on mote and on Hermes, side by side, each in its own throwaway clone.

    python benchmarks/run.py                 every task, both agents, one run each
    python benchmarks/run.py slug --runs 3   one task, three runs
    AGENTS=mote EFFORT=low python benchmarks/run.py

Each run writes results/<task>-<agent>-<n>.json (usage, seconds, exit code, the final answer),
a .diff from the commit the agent started at, and a .log with the end of the console output.
See README.md for the setup.
"""
import argparse
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

B = Path(__file__).resolve().parent
SRC = B.parent
HERMES_HOME = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
MOTE_HOME = B / "mote-home"
TIMEOUT = 45 * 60  # seconds for one run
REFLECTION = "Before moving on, look back over the work above."  # how mote's reflection turn starts
CODE = ("[Benchmark run: local only.] You are in a throwaway clone of a repository, checked out as it was when "
        "this request first came in. Work only inside this folder. Pushing, GitHub, messaging and deploys are "
        "disabled here; do not attempt them, and do not build to devices, simulators or emulators. Make the change, "
        "run the checks that cover it (unit tests, typecheck or lint), commit your work on the current local branch, "
        "and end with a short report of what changed and what you verified.\n\nThe request:\n{ask}")
QA = "[Benchmark run: local only.] Answer here only. Do not post, send, file or change anything.{where}\n\n{ask}"

# Nothing may leave the machine: no GitHub token, no git credentials, no SSH.
ENV = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
ENV.update(GH_CONFIG_DIR=str(B / "empty-gh"), GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="credential.helper",
           GIT_CONFIG_VALUE_0="", GIT_SSH_COMMAND="false", GIT_TERMINAL_PROMPT="0", TMPDIR=str(B / "tmp") + "/",
           HERMES_HOME=str(HERMES_HOME), MOTE_HOME=str(MOTE_HOME),
           PYTHONPATH=os.pathsep.join(filter(None, [str(SRC), os.environ.get("PYTHONPATH")])))


START = B / "tmp" / "BODY.md"  # mote's memory as it was before the first run


def load_tasks():
    path = Path(os.environ.get("TASKS", B / "tasks.py")).expanduser()
    spec = importlib.util.spec_from_file_location("bench_tasks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sh(*cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def fixture(files):
    """The sample repo, built once: a git repo with one commit on main."""
    src = B / "work" / "fixture-src"
    if not (src / ".git").exists():
        for name, text in files.items():
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text)
        sh("git", "init", "-q", "-b", "main", cwd=src)
        sh("git", "add", "-A", cwd=src)
        sh("git", "-c", "user.name=bench", "-c", "user.email=bench@example.com", "commit", "-qm", "init", cwd=src)
    return src


def source(task, files):
    """The repo a task starts from: the sample one, a folder on this machine, or a URL, cloned once."""
    repo = task["repo"]
    if repo == "fixture":
        return fixture(files)
    if "://" not in repo:
        return Path(repo).expanduser()
    cache = B / "work" / "cache" / repo.rstrip("/").split("/")[-1]
    if not (cache / ".git").exists():
        print(f"cloning {repo} (once)", flush=True)
        cache.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", repo, str(cache)], check=True)
    return cache


def setup():
    """Give mote the same soul, memory and skills as the Hermes home, in a home of its own."""
    for d in ("tmp", "empty-gh", "work", "results"):
        (B / d).mkdir(exist_ok=True)
    if (MOTE_HOME / "config.json").exists():
        return
    subprocess.run([sys.executable, "-m", "mote.cli", "home"], env=ENV, capture_output=True, check=True)
    if (HERMES_HOME / "SOUL.md").exists():
        shutil.copy(HERMES_HOME / "SOUL.md", MOTE_HOME / "SOUL.md")
    memories = sorted((HERMES_HOME / "memories").glob("*.md"))
    (MOTE_HOME / "BODY.md").write_text("\n\n".join(p.read_text(errors="replace") for p in memories))
    shutil.copy(MOTE_HOME / "BODY.md", START)
    for skill in (HERMES_HOME / "skills").glob("**/SKILL.md"):
        shutil.copytree(skill.parent, MOTE_HOME / "skills" / skill.parent.name, dirs_exist_ok=True)
    mine = Path("~/.mote/config.json").expanduser()  # the provider and model you already use
    if mine.exists():
        shutil.copy(mine, MOTE_HOME / "config.json")
    print(f"made {MOTE_HOME}: {len(list((MOTE_HOME / 'skills').glob('*/SKILL.md')))} skills. "
          f"Set the provider and model in its config.json.", flush=True)


def prepare(name, task, agent, n, files):
    label = os.environ.get("LABEL") or agent  # arms run at the same time, so the folder says which one this is
    work = B / "work" / f"{name}-{label}-{n}"
    shutil.rmtree(work, ignore_errors=True)
    if not task["repo"]:
        work.mkdir(parents=True)
        return work, None
    src = source(task, files)
    before = [f"--before={task['before']}"] if task.get("before") else []
    sha = sh("git", "-C", str(src), "rev-list", "-1", *before, task.get("base", "main")).stdout.strip()
    sh("git", "clone", "-q", str(src), str(work))
    sh("git", "checkout", "-q", "-b", "bench", sha, cwd=work)
    sh("git", "remote", "remove", "origin", cwd=work)
    for found in (src.glob("node_modules"), src.glob("*/node_modules")):
        for d in found:  # a copy-on-write clone of the installed dependencies, the same for both agents
            sh("cp", *(["-Rc"] if sys.platform == "darwin" else ["-R"]), str(d), str(work / d.relative_to(src)))
    return work, sha


def reference(task, work, sha):
    """What a right result looks like, for the grader: the change that was really merged, or the answer."""
    ref = task.get("reference", "")
    if not (ref and sha and task["kind"] == "code"):
        return ref
    return sh("git", "diff", sha, ref, "--", ".", ":(exclude)*.lock", cwd=source(task, {})).stdout[:30000]


def hermes_usage(session_id):
    db = sqlite3.connect(f"file:{HERMES_HOME}/state.db?mode=ro", uri=True)
    ids, frontier = [session_id], [session_id]
    while frontier:  # with the sessions it started
        frontier = [r[0] for p in frontier for r in db.execute("select id from sessions where parent_session_id=?", (p,))]
        ids += frontier
    marks = ",".join("?" * len(ids))
    calls, inp, read, write, out, tools = db.execute(
        "select sum(api_call_count), sum(input_tokens), sum(cache_read_tokens), sum(cache_write_tokens), "
        f"sum(output_tokens), sum(tool_call_count) from sessions where id in ({marks})", ids).fetchone()
    # The answer is the last thing the agent said with no tool call, not the console output.
    final = db.execute("select content from messages where session_id=? and role='assistant' and content != '' "
                       "and tool_calls is null order by id desc limit 1", (session_id,)).fetchone()
    return ({"requests": calls or 0, "in": inp or 0, "read": read or 0, "write": write or 0, "out": out or 0,
             "tool_calls": tools or 0, "sessions": len(ids)}, final[0] if final else "")


def mote_usage(before):
    """Usage from the session files this run made. The reflection turn is counted, and also shown on its own."""
    new = sorted((p for p in (MOTE_HOME / "sessions").glob("*.usage") if p.name not in before),
                 key=lambda p: p.stat().st_mtime)  # in the order they ran: the answer is that of the last session
    u = {"requests": 0, "in": 0, "read": 0, "write": 0, "out": 0, "tool_calls": 0, "sessions": len(new),
         "model_seconds": 0, "reflection": {"requests": 0, "in": 0, "read": 0, "write": 0, "out": 0}}
    final = ""
    for p in new:
        replies, reflecting = [], False
        for line in p.with_suffix(".jsonl").read_text().splitlines()[1:]:
            m = json.loads(line)
            if m.get("role") == "user" and isinstance(m["content"], str):
                reflecting = REFLECTION in m["content"]
            if m.get("role") == "assistant":
                calls = sum(b["type"] == "tool_use" for b in m["content"])
                u["tool_calls"] += calls
                replies.append(reflecting)
                if not calls and not reflecting:
                    final = "\n".join(b["text"] for b in m["content"] if b["type"] == "text") or final
        requests = [json.loads(line) for line in p.read_text().splitlines()]
        late = sum(replies)  # the reflection's requests are the last ones of the file
        for i, r in enumerate(requests):
            u["requests"] += 1
            u["model_seconds"] += r.get("secs", 0)
            for k in ("in", "read", "write", "out"):
                u[k] += r[k]
                if late and i >= len(requests) - late:
                    u["reflection"][k] += r[k]
        u["reflection"]["requests"] += late
    u["model_seconds"] = round(u["model_seconds"])
    return u, final


def run(name, task, agent, n, files):
    work, sha = prepare(name, task, agent, n, files)
    if task["kind"] == "code":
        prompt = CODE.format(ask=task["ask"])
    else:
        prompt = QA.format(where=" You are in a clone of a repository." if task["repo"] else "", ask=task["ask"])
    effort, model, provider = (os.environ.get(k) for k in ("EFFORT", "MODEL", "PROVIDER"))
    if agent == "hermes":
        cmd = [os.environ.get("HERMES", "hermes"), "chat", "-Q", "--yolo", *(["--reasoning", effort] if effort else []),
               *(["--provider", provider] if provider else []), *(["-m", model] if model else []), "-q", prompt]
    else:
        cmd = [sys.executable, "-m", "mote.cli", *(["-e", effort] if effort else []),
               *(["-m", model] if model else []), prompt]
    profile = (B / "sandbox.sb").read_text().replace("<BENCH>", str(B)).replace("<HOME>", str(Path.home())) \
        .replace("<HERMES>", str(HERMES_HOME))
    if agent == "mote" and START.exists():  # each run starts with the same memory: what one run learns, the next must not read
        shutil.copy(START, MOTE_HOME / "BODY.md")
    if agent == "mote":  # a task about skills names them, and each run starts with them as the task gives them
        for skill in task.get("skills", []):
            shutil.rmtree(MOTE_HOME / "skills" / skill, ignore_errors=True)
        for rel, text in (task.get("home") or {}).items():
            (MOTE_HOME / rel).parent.mkdir(parents=True, exist_ok=True)
            (MOTE_HOME / rel).write_text(text)
    before = {p.name for p in (MOTE_HOME / "sessions").glob("*.usage")}
    start = time.time()
    try:
        guard = ["sandbox-exec", "-p", profile] if shutil.which("sandbox-exec") else []  # a Mac has the seatbelt; CI does not
        if agent == "mote" and task.get("first"):  # an earlier session of its own, which may write to the home
            subprocess.run([*guard, *cmd[:-1], "[Benchmark run: local only.] " + task["first"]], cwd=work, env=ENV,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT)
        r = subprocess.run([*guard, *cmd], cwd=work, env=ENV, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=TIMEOUT)
        stdout, stderr, code = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        stdout, stderr, code = (e.stdout or b"").decode(errors="replace"), (e.stderr or b"").decode(errors="replace"), "timeout"
    seconds = time.time() - start
    if agent == "hermes":
        sid = re.search(r"session_id:\s*(\S+)", stdout + stderr)
        usage, answer = hermes_usage(sid.group(1)) if sid else ({}, "")
    else:
        usage, answer = mote_usage(before)
    diff = stat = commits = ""
    if sha:
        sh("git", "add", "-A", "-N", cwd=work)
        stat = sh("git", "diff", "--stat", sha, "--", ".", ":(exclude)**/node_modules", cwd=work).stdout[-1500:]
        diff = sh("git", "diff", sha, "--", ".", ":(exclude)**/node_modules", ":(exclude)*.lock",
                  ":(exclude)*.png", cwd=work).stdout
        commits = sh("git", "log", "--oneline", f"{sha}..HEAD", cwd=work).stdout
    res = dict(task=name, agent=agent, run=n, ask=task["ask"], effort=effort or "default", model=model or "default",
               reference=reference(task, work, sha), seconds=round(seconds), exit=code,
               usage=usage, answer=answer, base=sha, commits=commits, stat=stat)
    label = os.environ.get("LABEL") or agent  # the same harness on another model says so in the file name
    stem = B / "results" / f"{name}-{label}-{n}"
    stem.with_suffix(".json").write_text(json.dumps(res, indent=1))
    stem.with_suffix(".diff").write_text(diff)
    stem.with_suffix(".log").write_text(stdout[-20000:] + "\n=====STDERR=====\n" + stderr[-20000:])
    sent = sum(usage.get(k, 0) for k in ("in", "read", "write"))
    print(f"{time.strftime('%H:%M:%S')} {name:8} {label:8} run {n} {seconds:5.0f}s exit={code} "
          f"requests={usage.get('requests')} sent={sent}", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("tasks", nargs="*")
    p.add_argument("--runs", type=int, default=1)
    a = p.parse_args()
    module = load_tasks()
    missing = [n for n in a.tasks if n not in module.TASKS]
    if missing:  # a task lives in one file, and the file is chosen by TASKS; say which file has it, not a KeyError
        where = os.environ.get("TASKS", "benchmarks/tasks.py")
        print(f"no task named {', '.join(missing)} in {where}\nthere, the tasks are: {', '.join(sorted(module.TASKS))}\n"
              f"a task from another file needs TASKS: TASKS=benchmarks/rails.py python3 benchmarks/run.py "
              f"{' '.join(missing)}", file=sys.stderr)
        raise SystemExit(2)
    setup()
    if os.environ.get("PROVIDER"):  # the same provider and model for both agents: PROVIDER=openai MODEL=...
        path = MOTE_HOME / "config.json"
        model = {"model": os.environ["MODEL"]} if os.environ.get("MODEL") else {}  # -m takes only a name the config knows
        path.write_text(json.dumps({**json.loads(path.read_text()), "provider": os.environ["PROVIDER"], **model}, indent=2) + "\n")
    # ARMS="mote:haiku=claude-haiku-5-5,hermes:hermes-haiku=claude-haiku-5-5": the agent, the label, the model. No
    # agent prefix means mote, so ARMS="fable=claude-fable-5-2" still works.
    arms = []
    for spec in os.environ.get("ARMS", "").split(","):
        if "=" in spec:
            who, model = spec.split("=", 1)
            agent, label = who.split(":", 1) if ":" in who else ("mote", who)
            arms.append((agent.strip(), label.strip(), model.strip()))
    for name in a.tasks or module.TASKS:
        for n in range(1, a.runs + 1):  # the two agents work at the same time; runs and tasks go one after another
            if arms:  # one arm after another: each is this harness on another model, and the file name says which
                for agent, label, model in arms:  # -m only takes a name the config knows, so the config moves with the arm
                    os.environ["LABEL"], os.environ["MODEL"] = label, model
                    if agent == "mote" and os.environ.get("PROVIDER"):
                        path = MOTE_HOME / "config.json"
                        path.write_text(json.dumps({**json.loads(path.read_text()), "provider": os.environ["PROVIDER"],
                                                    "model": model}, indent=2) + "\n")
                    run(name, module.TASKS[name], agent, n, getattr(module, "FIXTURE", {}))
                continue
            threads = [threading.Thread(target=run, args=(name, module.TASKS[name], agent, n, getattr(module, "FIXTURE", {})))
                       for agent in os.environ.get("AGENTS", "hermes mote").split()]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    print("done; next: python benchmarks/grade.py, then python benchmarks/report.py", flush=True)


if __name__ == "__main__":
    main()
