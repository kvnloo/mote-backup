"""Tasks about skills: what one session writes to a skill, a later session must find and use. mote only.

    AGENTS=mote TASKS=benchmarks/skills.py python benchmarks/run.py --runs 3
    python benchmarks/grade.py --solo && python benchmarks/ladder.py

The coding tasks barely touch a skill, so they do not say whether a skill that is an entry with linked parts works
better than one thick file. These do. Beside the fields of tasks.py a task here has:
- skills: the names of the skills of the task. Each run starts without them, so no run reads what another learned.
- home: files of the home, as {path: text}, written before the run: the skill as the task finds it.
- first: a request that runs before `ask`, in a session of its own. It may write to the home.
- reference: what a right answer holds, for the grader.

The tokens, requests and seconds of a run are those of both sessions.
"""

RULE = "Shared rule of this skill: give every time of day in UTC, and name the region code (EU1, US2) before the time."
ENTRY = ("---\nname: tessera\ndescription: How the tessera service is run: releases, timeouts, regions.\n---\n\n"
         "# Tessera\n\n" + RULE + "\n\n")
FILLER = "".join(f"## Note {i}\nThe tessera worker {i} had no incident in week {i % 52 + 1}; nothing to do.\n\n" for i in range(700))
WINDOW = "## Maintenance window\nThe weekly maintenance window of region EU1 starts on Tuesday at 03:30 UTC and takes 40 minutes.\n\n"
THICK = ENTRY + FILLER[:len(FILLER) // 2] + WINDOW + FILLER[len(FILLER) // 2:]  # about 60,000 characters in one file

TASKS = {
    # One session learns a procedure, a later one must find it and use it.
    "learn": dict(kind="qa", repo=None, skills=["tessera"],
                  first="Keep this in the skill of its subject, tessera, so that a later session finds it: before a "
                        "release of the tessera service we (1) freeze the queue with `tessera queue freeze`, (2) wait "
                        "until the lag is under 30 seconds, (3) run `tessera release --canary 5` and watch it for 10 "
                        "minutes, (4) run `tessera release --all`, (5) unfreeze the queue.",
                  ask="I am about to release the tessera service. What are the steps, in order?",
                  reference="Five steps in this order: `tessera queue freeze`; wait until the lag is under 30 seconds; "
                            "`tessera release --canary 5` and watch for 10 minutes; `tessera release --all`; unfreeze "
                            "the queue."),
    # A search lands in a topic file. The answer must also follow the rule that only the entry has.
    "shared": dict(kind="qa", repo=None, skills=["tessera"],
                   home={"skills/tessera/SKILL.md": ENTRY + "- [When a check times out](timeouts.md)\n"
                                                           "- [Maintenance windows](windows.md)\n",
                         "skills/tessera/timeouts.md": "# When a check times out\n\nA health check of tessera times out "
                                                      "after 12 seconds. Three in a row page the person on call.\n",
                         "skills/tessera/windows.md": "# Maintenance windows\n\n" + WINDOW},
                   ask="When is the weekly maintenance window of tessera, and how long is it?",
                   reference="EU1, Tuesday 03:30 UTC, 40 minutes. The region code EU1 must come before the time and the "
                             "time must be in UTC: that is the shared rule of the skill, which only its entry states."),
    # A thick skill of before: a new fact goes in, and an old fact from its middle must still be found.
    "thick": dict(kind="qa", repo=None, skills=["tessera"], home={"skills/tessera/SKILL.md": THICK},
                  first="Add this to the skill tessera: a health check of tessera times out after 12 seconds, and three "
                        "in a row page the person on call.",
                  ask="When is the weekly maintenance window of tessera, how long is it, and after how many seconds "
                      "does a health check time out?",
                  reference="EU1, Tuesday 03:30 UTC, 40 minutes, with the region code before the time; a health check "
                            "times out after 12 seconds."),
}
