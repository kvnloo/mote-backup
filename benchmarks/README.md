# Benchmarks

Run the same request on mote and on Hermes, each in its own throwaway clone, then grade the
two results without names and print a table.

## Run it

    python benchmarks/run.py --runs 3    # every task, both agents, three runs each
    python benchmarks/grade.py           # blind packets, scored 1 to 5 by a model
    python benchmarks/report.py          # the table, with the spread of the runs

Other forms:

    python benchmarks/run.py slug             # one task
    AGENTS=mote python benchmarks/run.py      # one agent
    EFFORT=low python benchmarks/run.py       # the same effort for both agents
    TASKS=benchmarks/rails.py python benchmarks/run.py --runs 3   # real tasks
    PROVIDER=openai MODEL=<model> python benchmarks/run.py   # another provider and model, for both agents
    TASKS=~/private/tasks.py python benchmarks/run.py   # your own tasks

## A prompt to run it

Give this to a coding agent on a Mac that has Hermes, in a checkout of this repo. It runs the
benchmark, and it must say what it could not do in place of filling a gap.

```text
Run the mote benchmark against Hermes in this checkout and report the result. Read
benchmarks/README.md first and follow it.

1. Check the setup before any run, and stop with a clear list if something is missing: macOS with
   sandbox-exec, Python 3.10 or later, `hermes` on PATH and signed in with its gateway running,
   and model access for mote (benchmarks/mote-home/config.json, or ANTHROPIC_API_KEY). Say which
   model and effort both agents will use. Do not install anything and do not change my Hermes home.
2. Run the three sample tasks once to prove the setup: python benchmarks/run.py
   If a run fails, show the end of its .log in benchmarks/results/ and stop.
3. Run the real tasks three times each: TASKS=benchmarks/rails.py python benchmarks/run.py --runs 3
   This takes a long time and spends real tokens on both agents. Tell me the count of runs before
   you start, and keep going unless a run fails for a reason of the setup.
4. Grade and report: python benchmarks/grade.py, then python benchmarks/report.py
5. Give me the table of report.py as it is, then in plain words: which agent sent fewer tokens and
   by how much, which was faster, how the grades compare, and how wide the spread of the three
   runs is. A difference inside the spread is noise: say so.
6. Say what you could not do or did not check: a task that failed or timed out, a run you left
   out, a grade that looks wrong and why. Never fill a missing number with an estimate.

Do not push, do not open a pull request and do not edit the README. Leave benchmarks/results/ in
place so that I can read the answers, the diffs and the logs.
```

The six requests of the table in the main README are from a private repo, so this prompt runs
the tasks of `rails.py`, whose repository anyone can clone. Its table will not be the same one.

## What it needs

- macOS (`sandbox-exec`), and Python 3.10 or later. mote runs from this checkout; nothing is installed.
- `hermes` on `PATH` (or `HERMES=/path/to/hermes`), signed in, with its gateway running.
  `HERMES_HOME` names its home (default `~/.hermes`).
- Model access for mote. The first run makes `benchmarks/mote-home` and copies the soul, the
  memory and every skill of the Hermes home into it, so both agents start from the same
  knowledge. It copies `~/.mote/config.json` if there is one. If not, set `provider`, `model`
  and (for Vertex) `vertex_project` in `benchmarks/mote-home/config.json`, or set
  `ANTHROPIC_API_KEY`.

## The tasks

- `tasks.py`: three sample tasks that need no other repo: an answer from the prompt alone, an
  answer from a small repo, and a small fix with a test that fails before it. The runner
  builds that repo. Use it to check the setup.
- `rails.py`: eight real tasks from an open-source Rails app. Six are pull requests
  that were merged into its repository (`REPO` in the file), from a 6-line accessibility fix to a new MCP tool
  across five files. The agent gets the repo as it was just before the merge and the problem
  in a user's words. The grader also sees what was really merged. Two are questions that
  the repo answers. The first run clones the repo once.
- `skills.py`: three tasks about skills, for mote only: one session writes to a skill and a later one must find
  and use it; a search lands in a topic file and the answer must follow the rule of the entry; a thick skill of
  one file takes a new fact and still gives an old one. Each run starts with the skills as the task gives them.
- Your own: a file in the same shape, named in `TASKS`. A task names a `repo` (a folder or a
  URL), a `base` commit or a `before` time, and for the grader a `reference` (the commit that
  fixed it, or the answer).

The six requests of the table in the main README are from a private repo and are not here.

## What each file does

- `run.py`: clones the repo as it was (`before`), starts both agents at the same time under
  the sandbox, and writes `results/<task>-<agent>-<run>.json`, `.diff` and `.log`.
- `sandbox.sb`: no writes outside this folder, the Hermes home and a few caches. The
  environment has no GitHub token, no git credentials and no SSH.
- `grade.py`: the two submissions become A and B in a random order, with agent names and
  folders removed. The grader is the model in `mote-home/config.json`, or `GRADER=<model>`.
  `--packets` builds the packets only.
- `report.py`: one row per task and agent, with mean, lowest and highest. For mote it also
  says how long it waited for the model.

## How the numbers are taken

- **Answer:** the last message of the agent with no tool call, read from its session store.
  It is not the console output, which can hold diffs and tool previews.
- **Tokens sent:** input, cache read and cache write, summed over every request. For Hermes
  this includes the sessions it started. The calls it makes to a helper model for
  compression are not in its session totals, so its numbers are a lower bound.
- **Neither agent asks before a command.** Hermes runs with `--yolo`, and mote has no approvals. The sandbox is the guard.

## Limits

- Each agent is started by its own command line, so start-up time is in the seconds.
- The grader sees a diff, not a running app.
- One grader, one score per pair. Different graders can disagree by a point.
