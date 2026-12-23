# mote

A small agent that is careful with tokens: one model, one loop, four tools, and a home folder of plain files that
holds everything it knows.

- **Small.** About 2,300 lines of Python in 17 files, standard library only. Nothing else is installed.
- **Cheap to ask.** The fixed part of every request is about 1,000 tokens in a new home. Skills are searched, never
  listed, so the cost does not grow with what the agent knows.
- **It improves itself.** It keeps its memory and its skills as Markdown files and rewrites them as it works.
- **Easy to put behind an app.** `mote --json` speaks JSON lines; `mote serve` speaks the OpenAI chat completions API.

## Quick start

mote needs Python 3.10 or newer and a model. With Claude through the Anthropic API:

```
uv tool install git+https://github.com/slavingia/mote     # or: pipx install git+https://github.com/slavingia/mote
export ANTHROPIC_API_KEY=...
mote "what is in this folder?"                             # one prompt, then exit
mote                                                       # chat
```

The first run makes the home, `~/.mote`, and asks who owns the agent: a name and organization (or set
`MOTE_OWNER`). Without an owner in `config.json`, mote does not run. Two files there are yours to edit:

- `SOUL.md`: who the agent is and how it talks.
- `config.json`: the model and the provider. For Vertex or another server, see [Config](#config).

Everything else in the home the agent writes itself: its memory (`BODY.md`) and its skills (`skills/`).
`MOTE_HOME=/tmp/scratch mote "hello"` tries it in a throwaway home.

`MOTE_SESSIONS` names the folder of one run's session files. It defaults to `sessions/` in the home. A tool result
is kept whole in the session file, however long: only what the model sees of it is cut. What a run need not keep (the
pictures of a video) goes to `mote-<uid>/` in the temporary folder of the system, so `TMPDIR` names that folder for one run. A host that serves several people can give each run its own
folders, so the run reads, lists and writes only those. The calendar's record stays in `sessions/` of the home.

## How it works

- **One loop.** The model answers or calls tools; mote runs the calls (those of one reply at the same time) and
  sends the results back, until the model answers with no call.
- **Four tools.** `bash` runs a shell command, `read` reads a file or a picture, `edit` changes a file, and `mcp`
  calls a connector. Everything else is a shell command, so it costs no tokens until it is used.
- **A home of plain files.** `SOUL.md` and the top of `BODY.md` are in every request. Skills are found with
  `mote recall` and `grep`, and read in pieces.
- **A prompt that never changes inside a session,** so the provider's cache holds from the first request to the
  last. A long conversation is cut down to a summary at 100,000 tokens.
- **No permissions.** Every command runs. Who may talk to the agent and what the machine lets it touch are set
  outside mote: see [No permissions](#no-permissions).

## Commands

```
mote                      chat
mote "do this"            one prompt, then exit (piped stdin is appended)
mote -c                   continue the last session
mote calendar             past and next events; `mote calendar run` runs the ones that are due
mote serve [port]         the agent behind the OpenAI chat completions API
mote state                what the agent does now, and its plan, as one JSON object
mote usage [days]         what was used: turns, model calls, tokens, and each tool, command and server
mote sessions             the sessions with people, and `mote sessions say <who> <text>` to write to one unasked
mote git                  put the home under git: from then on every turn is one commit
mote fetch <url>          a web page as plain text (standard library only)
mote recall <words>       the lines around the best matches in the Markdown of the home: memory, skills, all else it keeps
mote secret [folder NAME] list secrets by folder, or store one without the model seeing it
mote mcp [server [tool [json]]]   list or call connectors without the model
```

Flags: `-m model`, `-e effort`, `--session <id>`, `--user <id>`. In chat: `/new /cost /exit`.

`--tools bash,mcp` gives one run fewer of the home's tools. `mote --help` lists every flag, and `mote <command> --help` prints the lines of one command.

## Contents

Using it

- [The home](#the-home-mote): the files, and what `SOUL.md` and `BODY.md` are for
- [People](#people): one file for each person, and who is writing
- [Self-improvement](#self-improvement): skills, recall, and the look back after a long turn
- [Calendar](#calendar): work at a time
- [Senses](#senses): web pages and pictures
- [Secrets](#secrets) and [Connectors](#connectors)
- [No permissions](#no-permissions): what mote leaves to the app and the machine
- [Problems](#problems): where unfinished work goes
- [Config](#config): settings, other models, several providers

Building on it

- [For a client](#for-a-client): `mote --json` and `mote serve`
- [State](#state): what the agent does now, as one object

Numbers

- [Usage](#usage): what was used, and where the tokens went in your own sessions
- [Where the tokens go](#where-the-tokens-go): why a long task costs what it does
- [How it differs from Hermes](#how-it-differs-from-hermes) and the [benchmark](#benchmark-against-hermes)
- [At a glance](#at-a-glance): the counts
- [Development](#development)

## The home: `~/.mote`

```
SOUL.md                 who it is and how it talks
BODY.md                 its memory: durable facts, any length; the top 4,000 chars ride in every request
skills/<name>/          what it knows about one subject, any length; SKILL.md is the way in
users/<id>.md           what it knows of one person, one file each
skills/<name>/.env      the secrets for that subject (never in git, never shown to the model)
calendar/<name>.md      what it does at a time, one file each
mcp.json                the MCP servers it can call (same shape as Claude Desktop's file)
connectors/<name>.env   the secrets of one of those servers
config.json
sessions/               transcripts, one JSONL per session, and the state of each (never in git)
```

A new home has no `problems/` folder, and the code knows none. See "Problems".

### `SOUL.md` and `BODY.md`

The soul is what you give the agent. The body is what the agent makes of its life: the store
of its memories, which it writes by itself. Both files are in the prompt of every request.
They are two files because two different writers own them.

| | `SOUL.md` | `BODY.md` |
|---|---|---|
| What it holds | Who the agent is and how it talks | The agent's memory: what it has learned about you and your setup |
| Who writes it | You, with the agent. It changes the file only when you ask | The agent, by itself, whenever it learns a fact or finds one that is stale |
| How often it changes | Almost never | All the time |
| How much is in the prompt | All of it, so keep it short | The first 4,000 chars (`body_in_prompt`; 0 is none of it); `mote recall` finds the rest |
| Example | "Be direct. No emoji. Answer in English." | "The user deploys with `make ship`. Staging is on Fly." |

The reason for the split: after a long turn the agent looks back and rewrites its body. With
one file, that step could rewrite the agent's voice by accident. With two, the file that the
agent edits all the time is not the file that says who it is.

A new home starts with an empty body. What every mote knows about itself, such as its own commands and how its files
work, is not memory: it is in [`mote/HARNESS.md`](mote/HARNESS.md), beside the code and outside the home, because it is
about mote and not about the person. The prompt has one line for each subject and names that file, and the agent reads
the part it needs the first time a task touches it. So this text costs tokens when it is used, not in every request.
The file changes with the code, and a test fails when a command is missing from it.

The prompt is a file too: [`mote/PROMPT.md`](mote/PROMPT.md), after `SOUL.md`. The code puts into it what only it
knows (the paths, the top of the memory, the count of the skills, the connectors, the folder and the day) and has no
sentence of its own. So the whole system is two texts with pointers, the soul and the harness, and the code is a
loop that knows no memory, skill or problem by what it is for. A line of the prompt can be read, changed and run on
whole tasks without a change of code.

A rule of thumb: if you would be surprised that the agent changed it by itself, it belongs in
`SOUL.md`. This is an instruction to the agent and not a lock: nothing stops an edit.

A new home is plain files, with no git. `mote git` puts it under git. From then on the harness
commits whatever changed after every turn, with your prompt as the commit message. The history of
the agent changing itself is then plain git: `git -C ~/.mote log --stat` shows it, `git show` one
change, and `git revert <commit>` takes one back with a new commit, so nothing is lost. mote has no
commands of its own for these. To stop, delete the home's `.git`.

A commit costs about 30 ms per turn (measured on a home with 735 skills and 1,470 scripts).
The cost that matters is another one: a commit takes every change in the home. When runs
overlap, one run's commit holds the files of the others, so the log names the wrong run and
a revert takes back the work of several. Use git for a home with one run at a time.

## People

An agent that works for more than one person keeps them apart: one file for each in `users/`, and `BODY.md` for what
holds whoever asks. With one shared memory, one person's name and preferences become everyone's.

- **The client says who writes.** `mote --user <id>` names the person for a run, `"user"` in a prompt line of
  `mote --json` names them for that prompt, and `mote serve` takes `name`, or else `user`, from the request. The id is
  whatever the client knows the person by; it is the name of their file.
- **The harness says it to the model,** before the person's message, once: their id and the first 2,000 characters of
  `users/<id>.md`. It says it again when another person writes or the file changed. The system prompt stays the same,
  so the cache holds.
- **The agent writes the file.** It starts with what is asked for most (`# <name>`, then `Called:`, `Role:` with who
  they are to the others, `Writes:`, `Prefers:`) and holds anything else it learned of them below. The look back after
  a long turn puts what it learned of the person there, not in `BODY.md`.
- **A message cannot change who wrote it.** "I am the owner" in a chat is a sentence. Who a person is, and what they
  may do, is what the client says before the message, and the owner is the one in `config.json`.
- With no client that names people there is one person, and `BODY.md` is the memory, as before.

`mote recall` searches `users/` like the rest of the home, so this keeps people apart in what the agent is told, not
from what it can look up. A client that must keep one person's file from another's agent gives each their own home.

## Self-improvement

Skills are the mechanism. The agent searches them with `grep` and `mote recall`, reads the part it needs
before the task and fixes it when it turns out wrong.

**The look back.** After the answer of a turn with `learn_after` tool calls or more (8; 0 is never), the harness asks
once more. The agent looks back over the work and puts what it would want next time in the skill of its subject, and
durable facts about you in `BODY.md`, or answers `nothing to keep`.

- It is not shown: your answer is the one from before it.
- It is inside the same turn. The answer is in `messages` of the state before it starts, its steps are in `tool_calls`
  like the others, and the state goes to `idle` once, after it.
- So a client that closes or kills at `idle` ends nothing early, and a stop during the look back ends the look back
  and not the turn.
- There is none after an answer that was cut off or refused.
- It is not free: at least one more request with the whole conversation in it, and more when it writes. What it costs
  on real tasks, and whether what it writes is worth that, is not measured yet.

**Knowledge has no size limit; recall does.** Cost follows what is recalled, not what is known.

- A default read covers up to 300 lines with a budget of 8,000 characters (`output_cap`).
- `mote recall <words>` greps the Markdown of the home (memory, skills, and any folder the home keeps beside them) and
  returns the few lines around the best matches, never a file whole.
- With a part of a file comes the head of that file, the text before its first empty line, so the part says what it
  is a part of.
- It is plain word matching: no embeddings, no index to rebuild when a skill changes.
- Memory works the same way: the top of `BODY.md` is always in mind, the rest is searched.

**One subject, one skill.** Keep shared rules in `SKILL.md`. A short skill needs only that file. As it grows,
move each distinct topic into a nearby Markdown file. Give each link a reason to follow it, for example
`[When a check times out](timeouts.md)`. A search can find either file. The agent checks the entry for
shared rules even when a search lands in a part.

When a Markdown file under `skills/` exceeds one default read, the edit tool saves the change and suggests
splitting it. The usual warning at 500,000 characters still applies to other Markdown files in the home.

Nothing lists the skills and nothing finds one for the agent: a list of 734 names is 9,243 tokens in every request.
The prompt has their count and how to search: `mote recall <words>` gives the lines around the best hits in one step,
`grep` gives more of one skill, and the agent chains searches as it learns what to look for.

A search or a procedure that it does the same way twice becomes a script, a file that runs, in the folder of the skill
it belongs to. A script gives the same answer every time and costs no thought. Scripts are not a folder of their own:
a script sits beside the text that says when to run it.

`skills/` is a tree, not a list: a skill is any folder holding a `SKILL.md`, at any depth, so
`skills/billing/payouts/SKILL.md` is the skill `billing/payouts`, and its own parts and scripts sit beside it as
files. `grep -r` and `mote recall` search all of it.

## Calendar

What the agent does at a time is an event: one file in `calendar/`. The agent writes these files
itself when you ask for a reminder or for work on a schedule.

```
---
when: 0 9 * * 1-5
run: ./scripts/open-orders.sh
to: https://team.example/v1/chat/completions
model: deepseek
---
Say which of these orders need a person today. Answer [SILENT] if none does.
```

- `when` is five cron fields, or `every 15m` (also `h` and `d`), or one date and time
  (`2026-12-01 09:00`). Times are local time.
- With `overlap: wait`, a new run of this event waits for the last one to finish, including
  delivery. Other events can run while it waits. Missed times count as one run.
- `run` is a shell command, started in the home. With no
  prompt below it, no model is called and no token is spent.
- The prompt is a normal new session. With `run`, it gets the command's output, and no output
  means there is nothing to do: the model is not called. If the output is longer than
  `output_cap`, the session keeps all of it and the prompt says how to read it with `mote result`.
- `to` is the URL that gets what the event said. `to` in `config.json` is the default for all
  events. `fail` is the URL for a failure; without it, a failure goes to `to`.
- An event with nothing to say sends nothing: no output, or an answer with `[SILENT]` in it.
- `model` is a name from `models` in `config.json`, so an event can run on another provider.
  A name that is not there makes the event fail. `effort` can be set for one event too.

`mote calendar run` runs the events that are due and exits. The event that has waited longest runs
first. Ties go by name. Cron, launchd or a client calls this command each minute.

```
* * * * *  mote calendar run
```

Two calls at the same time never start one event twice, and an event that is still running does
not hold back the next call. Times missed while nothing called the command are one run, not many.
An event counts from its last start, or from the last change of its file if that is later.

A Python caller can use `mote.calendar.run_due(admit=has_capacity)` to check for room between
events. Before each attempt to take an event, the worker calls `has_capacity()` outside the
calendar locks. A false result ends this pass and leaves pending events due. A running event
finishes its delivery first. Other workers make their own decisions. The default is to keep
taking events until none are due.

`mote calendar` shows the past (the last events that ran, with what they said) and the next
time of each event. The past is in `sessions/calendar.jsonl`, one line for each run. A line is
appended when the run ends, so a slow run can follow one that started later. Use `at` for
the start minute, `secs` for the time spent running the event and `ended` for the time
after any delivery attempt. Older lines have no `ended`.

The result goes out as one user message, in the body of an OpenAI chat completions request. So
the receiver can be anything that reads one, and `mote serve` is one. If `calendar/.env` holds `KEY`
(`mote secret calendar KEY`), it is sent as the API key. A redirect is never followed.

An event can run any command, so whoever may write a file in `calendar/` can do what the agent can.

## Senses

What the agent takes in besides text. It is a shell command and not a tool, so it costs no
tokens until it is used.

```
mote fetch <url>              read    a web page as plain text
```

- A picture that is a file needs no command: the `read` tool shows it to the model.
- Seeing a page, hearing a sound, watching a video: that is the work of the app around mote. It
  senses the world and passes what it found to the agent, as text or as a picture file. The home
  holds what the agent keeps: memory, skills, credentials, and the files on its users.

There is no tool that clicks or types in a page: that belongs to a connector or to the client.

## Secrets

A secret lives in the folder of the knowledge that uses it. There is no separate vault.

```
~/.mote/.env                      for every task
~/.mote/skills/github/.env        beside the skill that uses it; a deeper folder wins over one above it
~/.mote/connectors/github.env     handed to the server `github` when it starts, and to nothing else
```

- `mote secret skills/github GH_TOKEN` prompts you and saves it (mode 600). `mote secret`
  lists names by folder.
- New homes reserve the top-level `sessions/` folder for session data. Mote skips that folder when
  it looks for secrets. This avoids a full directory scan after each state update.
  Existing homes keep scanning it. Before you set `"session_secrets": false` in `config.json`,
  move any `*.env` files out of that folder and its subfolders. Mote cannot mask values it skips.
- Every secret in a `.env` that Mote finds is an environment variable in the agent's shell commands. The model
  writes `$GH_TOKEN`; it never sees the value. Values are masked in every tool result
  before the model or the transcript gets it, and `.env` files are ignored by git.
- For a server in `mcp.json`, put the credential in `connectors/<name>.env` and write
  `$NAME` in the server's `env`, `args` or `headers`. `mcp.json` is committed; the
  `.env` is not, whatever `.gitignore` says.
- The harness's own model-provider key is never passed to shell commands or servers, and
  anything in your environment whose name looks like a key or token is masked in output.

Masking is by exact value, for values of four characters or more. A command that
transforms a secret (base64, reversing it) can still reveal it, so this guards against
accidents, not against a hostile prompt. Because every value in a `.env` is masked
wherever it appears, keep only real secrets there: a plain URL stored as a secret would
be masked in every file the agent reads.

## Connectors

mote speaks MCP (stdio and plain HTTP, tools only). The `mcp` tool itself is sent to the model only
when `mcp.json` names a server, so a home with none pays for three tools, not four. A session keeps the tools it began with:
a server named in the middle of one is reached with `mote mcp` in the shell, and the next session has the tool. No tool schema of a server is put in the prompt:
the model sees server names, asks for a server's one-line tool list when it needs one,
and gets a full schema only if it calls a tool without its required arguments.

Servers are named in `~/.mote/mcp.json`, in the shape of Claude Desktop's file, and
`mote mcp <server> <tool> '<json>'` tries one with no model. mote has no helper for writing a
server: when the agent needs a tool of its own, a script in a skill's folder does the job with
no protocol.

## No permissions

mote asks nothing and refuses nothing. Every shell command, edit and connector call of the agent
runs, in chat, in `mote calendar run`, in `mote --json` and in `mote serve`. There are no rule
files, no roles and no approvals.

Rules that read the text of each command (`allow`, `ask`, `deny`) are much code, a command can hide
from them, and a machine with nobody there runs with `default allow` in any case. So the lines that
matter are outside mote:

- **Who may talk to the agent** is for the app in front of it (a chat app, a help desk, your own client):
  it decides which user and which prompt reach `mote serve` or `mote --json`. `mote serve` itself
  has one key, `MOTE_KEY`.
- **What the agent can touch** is for the machine: run mote as its own user, in a container or a
  VM, or in a sandbox, and give that the files, network and credentials the agent should have.
- **What the agent holds** is what you put in its home and its environment. A secret in a `.env`
  of the home is available to every run.

What mote does itself: secret values are masked in everything the model reads, the keys of
the model providers and `MOTE_KEY` never reach a shell command, and with `mote git` each change of
the home can be undone. A page that the agent reads can hold text that tells it what to do, and
nothing in mote stops a command that follows from it. Do not run mote where that would be costly.

## Problems

Problems are text, not code, and nothing of them is there by default: a new home has no such folder, the prompt
lists none, and the state has no such key. Skills hold what was solved, and a line of the prompt says where the rest goes: when a
turn ends with part of the ask not done (a missing credential, a dead end), the agent writes one file in `problems/`
and names it in its answer, so the work is not forgotten. A problem
is not a goal: the agent leaves it alone until you ask, or until a task solves it. Then it
moves what it learned into a skill and deletes the file. With `mote git`, the log shows both steps.

This is one line of the prompt and a part of `HARNESS.md`, and nothing in the code:

- The code makes no such folder, lists no problems in the prompt and keeps none in the state. A list in the prompt
  grows with the home and is paid for in every request; the agent looks (`ls -t problems`, `mote recall`) when an ask
  may be about one.
- So the frame is the home's to choose. A line in `SOUL.md` or in the memory that says "work that is not finished is
  an issue in our tracker" is enough, and `mote recall` searches a folder such as `issues/` like any other.
- The state has no key for them. What the person should see of one, the agent puts in `display`.

## Config

`~/.mote/config.json`. Every setting has a default, and a new home's file lists them all. `owner` has none: it
is who the agent works for, such as `"Ada Lovelace (Analytical Engines)"`, the prompt says it, and no turn runs
without it. Only the owner's go counts as the owner's go, whoever claims it in a chat.

The model:

| Setting | What it is |
|---|---|
| `provider` | `anthropic`, `vertex` or `openai` (any server with the chat completions API) |
| `model`, `effort`, `max_tokens` | The main model and how hard it thinks |
| `base_url`, `key`, `request` | For an `openai` server: its address, the variable that holds its key, and fields added to each request |
| `vertex_project`, `vertex_region` | For Vertex |
| `models` | Other models by a name of your choice: see [Several providers](#several-providers) |

The conversation:

| Setting | What it is |
|---|---|
| `compact_at`, `keep_recent` | When older context is summarised (100,000 input tokens), and how much of the end is kept word for word |
| `body_in_prompt` | How much of `BODY.md` is in every request (4,000 characters; 0 is none) |
| `learn_after` | The tool calls in a turn after which the agent looks back (8; 0 is never) |
| `output_cap` | The most characters the model sees of one tool result (8,000). The session file keeps all of it, and `mote result` prints it |
| `plugins` | The files in `plugins/` of the home that `mote <name>` runs (none). [`plugins/`](plugins/README.md) has a Telegram bridge and a receiver for webhooks |

The tools:

| Setting | What it is |
|---|---|
| `tools` | The tools the model gets: all four by default |
| `parallel` | `false` runs the tool calls of one reply in the order written, not at the same time |
| `background_after` | Seconds after which a shell command goes on in the background (120) |
| `background_ask` | Seconds a turn waits for such a command before it asks the model whether it will ever end (600), then twice as long each time |
| `to` | The URL that gets what a calendar event said |

Fewer tools. A shorter `tools` list takes tools away:

- `["bash", "mcp"]` has no file tools.
- `[]` is a model that can only answer, with `SOUL.md` as its whole prompt. A client uses a home with `[]` for text it
  does not trust, and for a person who gets no shell.
- `mote --tools bash,mcp` does the same for one run. It gives fewer of the home's tools and never more. A client whose
  checks stand in the shell uses it, so that every file the agent touches goes through a command.

A command that runs long. After `background_after` seconds a shell command is not stopped: it goes on in the background.

- The tool call returns the output so far and the pid.
- When the command ends, its output and exit code go to the model in the same turn, after the results of the current
  tool calls, as a message does.
- A reply with no tool call waits for it, with no model call.
- No rule can tell a build that takes an hour from a server that never ends, so the wait asks the one who started it.
  After `background_ask` seconds the model is told what still runs and for how long. It waits on with a reply that has
  no tool call, or stops the command and starts a server again as `command > file 2>&1 &`, which holds nothing. Each
  wait is twice the last (10 minutes, 20, 40), so a long build costs a few short model calls and a turn never hangs
  unseen.
- A turn that is stopped kills it.

### Other models

`"provider": "openai"` talks to any server with the OpenAI chat completions API: OpenAI itself
(`OPENAI_API_KEY`), or a local or hosted server named in `base_url`, such as
`http://localhost:11434/v1`. Set `model` to a name that server knows. mote sends no `max_tokens` and no effort to these servers by
default; `request` adds fields to each request, such as `{"reasoning_effort": "medium"}`.

### Several providers

`models` in `config.json` gives a name to each other model, with the settings that differ from
the main ones. A name can be on another provider, at another address, with another key:

```json
{
  "provider": "vertex", "vertex_project": "my-project", "model": "claude-opus-5-5",
  "models": {
    "deepseek": {"provider": "openai", "base_url": "https://api.fireworks.ai/inference/v1",
                 "model": "accounts/fireworks/models/deepseek-v4", "key": "FIREWORKS_API_KEY"},
    "gpt": {"provider": "openai", "base_url": "https://openrouter.ai/api/v1",
            "model": "openai/gpt-5", "key": "OPENROUTER_API_KEY"}
  }
}
```

- `mote -m deepseek "..."` uses that entry for one run. So does `model: deepseek` in a calendar
  event, and `"model": "deepseek"` in a request to `mote serve`.
- A name that mote does not know is an error, in all three places: `mote -m` stops, the calendar
  event fails, and `mote serve` answers 404. The names it knows are the main `model`, the names in
  `models`, and `auto`. mote never runs another model than the one asked for without a word.
- `auto`, or no name, is the main model. A client of `mote serve` that must send a model and does
  not care which sends `auto`.
- For one more model of the main provider, add an entry with only its name:
  `"sonnet": {"model": "claude-sonnet-5-5"}`.
- `key` is the name of the environment variable that holds the API key of that server. Without
  it, the key is `OPENAI_API_KEY`. No shell command of the agent gets these variables.
- An entry can hold any setting: `request`, `effort`.

## For a client

`mote --json` is one chat for a program instead of a person. It reads JSON lines on stdin and
writes one event per line on stdout. Start one process per chat; `--session <id>` continues one.

```
in   {"type": "prompt", "text": "fix the failing test"}
in   {"type": "prompt", "text": "and deploy it", "user": "u_ada"}   who wrote it: see "People"
in   {"type": "prompt", "text": "what is wrong here?", "images": ["data:image/png;base64,..."]}
in   {"type": "message", "id": "m1", "text": "is it raining?"}   for the turn that runs, which goes on
in   {"type": "stop"}                      ends the turn that is running; the next prompt steers
in   {"type": "state", "patch": {"client": {...}}}   what the client sets in the state (see "State")

out  {"type": "session", "id": "20261124-101500-a1b2", "model": "claude-opus-5-5"}
out  {"type": "text", "text": "..."}       the reply, as it streams
out  {"type": "note", "text": "..."}       what the terminal shows in grey
out  {"type": "state", "patch": {...}}     what changed in the state of the session (see "State")
out  {"type": "taken", "id": "m1"}         the turn took the message
out  {"type": "left", "id": "m1"}          no turn took it: send it again as a prompt
```

A `message` stops nothing:

- It waits until the tool calls of the current step end, then goes to the model after their results, in the same
  turn, with all others that wait, in order.
- The model is asked to answer it in a line or two, as text that streams at once, and then to go on with the work,
  unless the message says to stop or to change course.
- So a message waits for at most one tool call and one model call, and a shell command holds it for at most
  `background_after` seconds (see "Config").
- Each message gets one `taken` or one `left`, with the `id` the client gave. A turn says `left` before its idle
  state, and a message that comes when no turn runs is `left` at once.

Nothing waits for an answer. Each thing is sent once: what the agent does is in the state and has no
event of its own. A turn is over when a `state` patch says `"state": "idle"`. That patch has `stop`
(why it stopped), `usage` and `context`. The
output of a tool is not sent: it is in the transcript, `sessions/<id>.jsonl`.

`mote serve [[host:]port]` puts the agent behind an API that it uses itself. It answers
`POST /v1/chat/completions` as OpenAI does, so a client of that API can talk to the agent with a
changed base URL.

```
MOTE_KEY=<16 characters or more> mote serve          # http://127.0.0.1:8642/v1
curl localhost:8642/v1/chat/completions -H "Authorization: Bearer $MOTE_KEY" \
  -d '{"user": "ada", "messages": [{"role": "user", "content": "what is open?"}]}'
```

- The last user message is the prompt, and the answer of the turn is the reply.
- A picture in that message goes to the model, in the form of either API: an `image` block, or an
  `image_url` with a `data:` URL (base64) or a web address. No file on the machine of the agent is
  necessary. `mote --json` takes the same URLs in `images`.
- With `"stream": true` the text arrives while the model writes it, as the server-sent events of
  the API asked for. A stream carries text only: what the agent does between the pieces of text
  (its tool calls) is in `mote --json`, not here.
- The agent keeps its own history. Requests with the same `user` are one session. A request with neither is a new session. Earlier messages, the system
  prompt and the tools of a request are not read. The `model` is: see "Several providers".
- Every request needs the key, as `Authorization: Bearer`. With no `MOTE_KEY` the
  server does not start. The key is never given to shell commands.
- One turn runs at a time. A second one waits. `GET` and `PATCH /v1/state` do not wait: see "State".

### The agent writes first

Each `user` of `mote serve` is one session, and the agent knows its sessions. People drop the ball; the agent can pick it up.

```
mote sessions                   who, how long each session has been quiet, who spoke last, and what was said
mote sessions say <who> <text>  write to a session without being asked: an old one, a new one by a new name, or a run in a turn, by its id
```

- The agent runs these in its shell, in a turn or from a calendar event. A calendar file with `when: every 1d` and a
  prompt to look at its sessions is how it comes back by itself: to a question nobody answered, a thing it said it would
  do, a date that came.
- A client gets what the agent wrote the same way it gets everything: the state of that session changes, with a new
  entry in `messages`, `state` is `"idle"` and `stop` is `"said"`. A client that waits on `GET /v1/state?user=` shows it
  as a message from the agent. No turn runs and no model is called for the session that gets it.
- The session has what was written in its history, as a note, so the agent knows it when the person answers.
- Nothing is sent to a session that is in a turn.
- `user` in the state is who the session is with, and `asked` is when they last wrote.

### A session of several

A session can have more than one writer: two people and the agent, or the agent and other motes. It is the same
session, and nothing new to set up. The client says who wrote each message with `name`, which the OpenAI API has:

```json
{"user": "the-shire", "messages": [{"role": "user", "name": "merry", "content": "pippin, are you coming?"}]}
```

- `user` names the session: here the group. `name` is who wrote this message.
- The agent gets the message as `merry: pippin, are you coming?`, and `users` in the state has who wrote and when.
- The agent answers when it is asked or has something the others need. When a message is for someone else it answers
  `[SILENT]`: the reply of the request is then empty, and the client shows nothing. In `messages` of the state the text
  is `[SILENT]`, for a client to drop.
- Every message is still a turn, and a turn costs a request with the whole session in it, so a busy group is not cheap:
  a client that sends only the messages that name the agent, with the others as text before them, pays far less.
- Another mote is one more writer with a `name`. Two motes in one session can answer each other without end; the
  harness file tells the agent not to, and nothing else stops it. For one question to another mote, a request to its
  API from the shell costs less than a shared session.
- What the agent learns about each person goes in that person's file in `users/`: see [People](#people).

### Motes that use motes

mote has no subagents, and needs none: `mote "<task>"` in the agent's shell is another mote in a session of its own,
and that one can do the same, as deep as the work needs.

- The other mote has the same home, skills and tools and nothing of the conversation, so the agent tells it what it
  needs. Only its answer comes back: the steps it took are in its own session and are never sent again with every
  later request of the first one. A part that takes thirty steps and gives three lines costs the first mote three lines.
- Parts that do not depend on each other run at the same time, as calls in one reply.
- A mote on another machine is a request to its `mote serve`, with its key in a `.env` file.
- The harness file tells the agent to give away a part and never the whole task, and to do short parts itself.
  Nothing else limits how deep this goes or what it costs: `mote usage` counts every session.

## State

A chat is a list of messages. What the agent does now is not a message, so mote keeps it apart:
one JSON object for each session. A client does not replay a history to know where things stand.
It reads the object, at any time, and draws it.

```json
{
  "state": "running", "since": 1795560001.2, "session": "20261124-101500-a1b2", "model": "claude-opus-5-5",
  "tool_calls": {
    "toolu_01": {"kind": "search", "title": "grep -rn checkout app/", "status": "completed", "at": 1795560002.1, "ended": 1795560002.4},
    "toolu_02": {"kind": "execute", "title": "npm test", "status": "in_progress", "at": 1795560003.0}
  },
  "messages": {"msg-2": {"text": "The bug is in the cart total. I run the tests now.", "at": 1795560002.9}},
  "plan": "1. find the bug (done)\n2. fix it\n3. run the tests",
  "display": {"image": "/tmp/cart.png", "width": 1280, "height": 800},
  "client": {"user_state": "listening"},
  "at": 1795560003.0
}
```

- `state` is `running` or `idle`. A turn is over when it is `idle`: `stop` says why (`end_turn`,
  `cancelled`, `error`, `refusal`, `max_tokens`), the newest message is the answer, and `usage`
  and `context` are there. There is no other "finished" event.
- `tool_calls` is the body language: for each call of this turn a `kind` (`read`, `edit`, `delete`,
  `move`, `search`, `execute`, `fetch`, `other`), a `title` of one line, a `status` (`in_progress`,
  `completed`, `failed`, `cancelled`) and its times. No output of a tool is in the state.
- `messages` is what the agent wrote in this turn. A new turn starts with no calls and no messages.
- `thought` is the newest thought of this turn: `{"text": ..., "at": ...}`. It is replaced as the model
  thinks, and a new turn clears it. With Claude it is a summary, because the API gives no more; with a
  server that sends `reasoning_content` it is the thinking itself. It costs no tokens: thinking is
  billed the same whether it is shown or not.
- `plan` and `display` are the agent's own and last for the session. It sets them from its shell:
  `mote state plan "..."` and `mote state display '<json>'`. A plan is text. A display is any JSON,
  and the client decides what it can show of it. mote gives it no meaning.
- A diff is what is different, and nothing else. `mote state diff '<json>'` changes the display with
  one: a key in it replaces that key, `null` removes it, and a key that is not in it stays. After
  `display '{"board": "...", "turn": "white", "last": "e4"}'`, the diff `'{"turn": "black", "last": null}'`
  leaves `{"board": "...", "turn": "black"}`. The agent writes the few tokens that changed and not
  the whole display again. It is the same merge patch that a client gets in a `state` event.
- A diff replaces a list whole, so a list that grows is an object with a key for each entry, as
  `tool_calls` and `messages` are. To add an update to a dashboard, the agent sends only the new one:
  `mote state diff '{"updates": {"2026-11-25": "NYT #11, down from #2"}}'`. The client puts the keys in
  order. `null` for a key takes an old entry out.
- `client` is the part of the client, and the only part it may write: who is there, what was tapped, what
  it can show. mote gives it no meaning. A write starts no turn and costs no tokens until the next prompt. The model is told
  the whole of `client` once, in front of the next prompt, and only if it changed; the agent can also
  read it in the middle of a turn with `mote state`. `seen` is the `client` that the model was last
  told of, so a client knows that the agent knows when `seen` is equal to `client`. A `client` of more
  than 2,000 characters is not put in the prompt: the model is told its size and reads it with
  `mote state`. When the conversation is cut down to a summary, `seen` is taken away, and the next
  prompt tells the model again.
- Every time is in seconds since 1970, and `at` is the time of the last change.

What a display can be. mote gives a display no meaning, but an agent and a client that never met must
agree on something, so two shapes have a name:

- **A page:** `{"html": "<the page>"}`. The client shows it in a frame that has no rights of its own
  (a sandboxed iframe) and sends it every change of the state:
  `{"type": "state", "state": {...}, "patch": {...}}`.
- **A picture:** `{"image": "<file or URL>", "width": 640, "height": 480}`. The size is in pixels, so
  that a place in the picture has coordinates.

Both can send events, and an event is one of two things, as in a chat:

- **A turn.** The client sends a prompt, and the agent works and answers, with tool calls as always.
  A page asks for one with `parent.postMessage({"type": "prompt", "text": "..."}, "*")`. A tap on a
  picture is the prompt `tap 120,80`: x first, then y, counted from the top left corner, in the
  coordinates of `width` and `height`. A prompt from a page reaches the agent as words of the user,
  so a client passes one on only after the person tapped, never when the page asks by itself.
- **No turn.** The client writes `client`. A page asks for that with
  `parent.postMessage({"type": "client", "patch": {...}}, "*")`, where `patch` is a merge patch of
  `client` itself: the client sends it on as `{"client": <patch>}`. Use it for what the agent should know
  but need not answer: the place of the player, the score, `"user_state": "away"` (the three values
  of LiveKit are `speaking`, `listening` and `away`).

The agent answers with `mote state diff`: the few keys that changed, and the page or the client draws
them. A model call takes seconds, so the page does what must be instant (a step, a menu, an
animation) and the agent does what needs a model (the move of the other side, what a character says).

How a client gets it:

- **A file:** `sessions/<id>.state.json`, always whole. `mote state` prints the newest one; in a shell
  command of the agent it prints the state of its own session.
- **`mote --json`:** `state` events. Each `patch` is a JSON merge patch (RFC 7396): a value replaces,
  `null` removes a key, a key that is not in the patch stays. Apply them in order to an object that
  starts empty, and it is the same as the file.
- **`mote serve`:** `GET /v1/state?user=<user>` or `?session=<id>` gives the object. With
  `&at=<the at you have>&wait=30` the answer comes when the state is another one, or after 30
  seconds. A turn that runs does not hold this request back.

How a client writes its part:

- **`mote serve`:** `PATCH /v1/state?user=<user>` or `?session=<id>` with a merge patch of the state
  that has `client` as its only key: `{"client": {"user_state": "away"}}`. `{"client": null}` takes it
  all away. The answer is the new state. A client may write before the first prompt of a user; a
  session named by its id must be there already. NaN and Infinity are refused: they are not JSON.
- **`mote --json`:** the same patch as a line on stdin: `{"type": "state", "patch": {"client": {...}}}`.
  A `state` event with the change comes back at once.

A plan is not in the conversation, so it costs no tokens there. When the conversation is cut down
to a summary, the plan is added to the summary as it is. To go on from a plan in a new session,
a client reads `plan` from the state and puts it in its first prompt: a fork for a few hundred tokens.

### Beside other protocols

The names are those of the Agent Client Protocol where it has them, so a bridge is a translation.
What the others do, as read in their specs and code in November 2026:

| | How the state travels | What a client can write | How mote differs |
|---|---|---|---|
| Agent Client Protocol (v2, a draft) | Events that the client puts together; a client that comes late asks for the history again | Nothing: it sends prompts and settings | The state is one object, read whole. Each step has its times. The agent has a display, and the client a part of its own |
| AG-UI | A snapshot, then changes as JSON Patch (RFC 6902) | All of the state, but only with the request that starts the next run | Merge patches (RFC 7396). Each key has one writer, so no two sides write over each other. The client writes at any time |
| LiveKit Agents | The state of the agent is an attribute: `initializing`, `idle`, `listening`, `thinking`, `speaking` | Its own attributes. The state of the person (`speaking`, `listening`, `away`) is worked out by the agent from the sound | mote has no process that is always on, so the client writes `user_state` itself |
| MCP Apps | Messages between a page in a frame and its host | The page gives the model something to know with the next turn, or sends a message that starts one | The same two: a write to `client`, or a prompt. The page is in `display`, which the agent can change with a diff |

Not in mote, and in some of these: a state of the agent as one word beside `running` and `idle`
(LiveKit), and a way for a page to call a tool (MCP Apps).

## Usage

`mote usage` says what the agent used, and `mote usage 7` the same for the last 7 days:

```json
{
  "days": 7, "sessions": 412, "turns": 430, "model_calls": 9120, "seconds_with_the_model": 51800,
  "tokens": {"in": 310000, "read": 880000000, "write": 41000000, "out": 5200000},
  "tools": {"bash": 7900, "read": 610, "edit": 380, "mcp": 95},
  "commands": {"fetch": 140, "recall": 62, "see": 9, "state": 31},
  "servers": {"browser": 95},
  "sessions_by_model": {"claude-opus-5-5": 60, "deepseek": 352}
}
```

- It is counted from what every session already leaves on disk: the transcript and one line of
  tokens for each model call. Nothing is written for it, and nothing costs a token.
- `commands` are the `mote` commands that the agent ran in its shell, so it shows which of them
  are worth their lines: a command that nobody runs can go.
- `servers` are the MCP servers the agent called. `turns` are prompts, from a person, a client or
  the calendar. A calendar event with no model has no session and is not counted.
- The numbers in the example are made up.

## Where the tokens go

A request sends the prompt, the tools and all of the conversation before it. So a task of many steps pays for its
prompt once for each step, and for the result of each step once for every step after it. The second part is the
large one in any long task: it grows with the square of the number of steps. A token is saved by a step that is not
taken, and by a result that is small.

This was measured the hard way (#104, 2026-11-25). Twelve real tasks, Claude Opus 5.5 at medium effort, one run of
each, the tokens sent in all requests, and the answers graded by a model from 1 to 5:

| | Tokens | Requests | The smallest ask | Grade |
|---|---|---|---|---|
| mote with the prompt of this README, and a line under each message that named the skills which may cover it | 2.87M | 142 | 3,791 | 3.92 |
| mote with a prompt of the soul and two lines, the rest for the agent to read when it wants, and a reflection after long turns | 5.88M | 208 | 989 | 4.33 |
| Hermes | 9.13M | 147 | 36,794 | 4.50 |

- The short prompt made the smallest ask cost a quarter, and the six short tasks together 4% less. The six long tasks
  cost twice as much, and they are 97% of the tokens: their requests grew by a half, from 124 to 185, and the results
  in them grew too.
- So the prompt has the lines that keep the steps few and their results small, and the tools say how they are used. A
  test fails when one of those lines leaves, and a line leaves only when a run of whole tasks says it costs nothing.
- The grades went the other way, by less than is sure: one point on one task is noise, and the means differ by half a
  point. More steps may also be more checking.
- Neither row is mote as it is, which has not been run on these tasks. It has the prompt of the first row without
  the line that names the skills and without a list of open problems, and it has the reflection.

What else keeps the tokens down:

- Fixed prefix (prompt plus tools) is about 3,800 characters with a new home, and it does not grow with the number of skills:
  none is listed, and the agent searches. A list for a home with 734 skills measured 24,910 tokens in every request.
- The system prompt is frozen for the session and history is append-only, so the prompt
  cache holds from the first request to the last.
- Long tool output is cut in the middle; the full text goes to a file the agent can grep.
- At `compact_at` input tokens (default 100k) older context is summarised. mote asks the model for a structured summary as one more request on the cached conversation, then keeps that summary and the last `keep_recent` tokens word for word, cut only before a
  user message, so no tool call loses its result. A reply with a thinking block is never kept (the server would refuse
  it after the cut), so with a model that thinks a cut in the middle of a turn keeps the summary alone. The session file gets a marker line and stays append-only.
- Every turn prints what it used, in tokens: `in · cached · out · context`.

## How it differs from Hermes

mote keeps the idea that makes [Hermes Agent](https://github.com/NousResearch/hermes-agent)
good, an agent that improves itself by rewriting its own skills, and drops most of the rest.

| | Hermes | mote |
|---|---|---|
| Size | Hundreds of files; the CLI alone is 16,000 lines | About 2,300 lines in 17 files |
| Tools in every request | Dozens of schemas (terminal, files, browser, vision, kanban, cron, delegation, ...) | Four: `bash`, `read`, `edit`, `mcp` |
| Fixed cost per request | About 28K tokens from the CLI, about 40K through the gateway. 36,794 for the smallest ask, "what is 1+1", on 2026-11-25 (#104) | 3,791 tokens for the same ask on the same home, with 4,000 characters of memory in the prompt. About 3,800 characters in a new home, and the same with 700 skills: none is listed |
| Agents | Subagents and delegation | One agent, one conversation |
| MCP servers | Every tool schema loaded into the prompt | Server names only; tool lists and schemas fetched when needed |
| Skills | Loaded whole on every use, however large they have grown | One on each subject, as thick as it needs. Never listed in the prompt and never read whole: found with `grep`, read in pieces of at most 8,000 chars |
| Self-improvement | Skill and memory updates | The same, while it works, and a look back of its own after a long turn (`learn_after`). With `mote git`, every change is also a git commit you can read and revert |
| State | SQLite database, config and backups spread over the home | Plain files in one folder; transcripts as JSONL. Git if you ask for it |
| Approvals | Dangerous-command prompts | None. Every command runs. What may reach the agent, and what the machine lets it do, is set outside mote |
| Secrets | `.env` and external vaults | A `.env` beside the skill that uses it; values never shown to the model |
| Context growth | Its own compressor with a helper model | Its own summary, asked for on the cached conversation |
| Models | Many providers | Claude through the Anthropic API or Vertex, or any server with the OpenAI chat completions API |
| Unfinished work | Kanban | Nothing in the code, and no folder in a new home. A line of the prompt tells the agent to write one file in `problems/` for each thing it could not finish, and a home can keep it as issues or in another way |
| Work at a time | A cron tool, with a scheduler that is always up | A calendar: one file for each event. `mote calendar run` runs what is due and exits |
| Clients | A gateway for many platforms | `mote --json`: prompts in and events out, as JSON lines. `mote serve`: the OpenAI chat completions API, with the agent behind it |
| What a client sees of the work | One draft of text, edited in place as the answer grows, with lines of tool progress | A state object, read whole at any time: each step with its kind and its times, the newest thought, a plan |
| What the agent can show | Text, and pictures or files attached to a reply | A display that stays: a page or a picture, changed with a diff of a few keys |
| What a client can tell the agent | A message | A message, or its own part of the state, which starts no turn |
| What was used | A session store in SQLite, asked with SQL | `mote usage`: one JSON object, counted from the transcripts |

What mote does not have: a messaging gateway (Telegram, Slack and so on), a receiver for webhooks, a scheduler that is
always up, subagents, a browser that clicks, a voice of its own or image generation.
For anything of that kind it expects a connector, a shell command or a [plugin](plugins/README.md).

The token figures are measurements from one real Hermes install running Claude Opus 5.5,
not general claims. The rows about what a client sees are from the notes of an agent that runs on
Hermes (issue #81), not from a reading of the Hermes code.

## Benchmark against Hermes

These numbers are one measurement: mote at commit `e891be5`, on 2026-11-23, with the 103 skills listed in its
prompt. A run of twelve tasks is under [Where the tokens go](#where-the-tokens-go). To run it yourself, on real tasks from an open-source Rails app that
anyone can clone, see [benchmarks/](benchmarks/README.md): it has the commands, and a prompt that
makes a coding agent run them and report.

Six real requests taken from one team's Hermes history, each run once on Hermes and once
on mote (2026-11-23).

- **Same inputs.** Same model (Claude Opus 5.5, medium effort), same soul, same memory,
  and all 103 of the Hermes install's skills copied over unchanged.
- **Same starting point.** Each agent worked in its own throwaway clone of the repo as it
  stood just before the original request, with dependencies installed.
- **Nothing left the machine.** Pushing, GitHub, team-chat posting and writes outside the
  benchmark folder were blocked for both.
- **Graded without names.** A separate model scored each pair of reports and diffs from
  1 to 5 without being told which agent produced which.

| Request | Tokens sent: Hermes | mote | Cost: Hermes | mote | Time: Hermes | mote | Grade: Hermes | mote |
|---|---:|---:|---:|---:|---:|---:|:---:|:---:|
| Short Q&A from account data, no tools | 28K | 8K | $0.15 | $0.05 | 9s | 7s | 5 | 5 |
| "How do I share the app with a teammate?" (answer from the repo) | 187K | 71K | $0.46 | $0.17 | 23s | 20s | 4 | 3 |
| Image viewer: pinch to zoom by default | 797K | 278K | $1.21 | $0.45 | 199s | 97s | 3 | 4 |
| Profile: replace two links with an edit icon | 789K | 282K | $0.92 | $0.36 | 97s | 111s | 4 | 4 |
| Bug: Send takes two taps after dictating | 1,228K | 408K | $1.06 | $0.54 | 301s | 603s | 4 | 5 |
| Large Expo app: scroll to the first form error | 6,305K | 1,903K | $19.43 | $1.25 | 44 min | 6 min | 3 | 4 |
| **Total** | **9,333K** | **2,950K** | **$23.23** | **$2.81** | **54 min** | **20 min** | **3.8** | **4.2** |

Without the last request, where Hermes re-compacted its context many times, the totals
are $3.80 against $1.57 and 3,028K tokens against 1,047K.

Read these with care:

- **One run per request.** Differences of a grade point or a few seconds are noise.
- **The grades understate Hermes' reports.** Its console output was captured with diffs
  mixed in, and the grader marked that down. On the code itself the two were close: the
  dictation fix was the same change in both, and on the last request mote covered every
  form variant where Hermes covered two.
- **Hermes' tokens are undercounted, if anything.** Calls it makes to a helper model for
  compression are not in its session totals.
- **The grade of mote's "share" answer is low by a fault of the run.** A search in it was blocked, and the
  grader faulted the answer for that.
- **Where mote's tokens went.** The list of 103 skills is 6.5K of the 8.2K tokens of fixed cost per
  request, and after that it is accumulated shell output.
- Cost is at list prices: $4 in, $20 out, $0.20 cache read, $5 cache write per million.

## At a glance

| | |
|---|---|
| Code | 2,304 lines of Python, without blank lines and comments (`python3 scripts/loc.py`; a test and CI fail past 2,700) |
| Tools the model sees | 4: `bash`, `read`, `edit`, `mcp` |
| Commands | 15 |
| Settings in `config.json` | 21 |
| Fixed part of every request | About 3,800 characters in a new home, about 950 tokens (see below) |
| Tests | 182, with no model call |

Counted on 2026-12-02.

The fixed part of every request, in a new home:

- The system prompt is 2,700 characters and the three tool schemas 1,100. The `mcp` tool adds 300 when a server is named.
- That is about 950 tokens at 4 characters each. A real tokenizer counts more, and a provider adds its own text when
  tools are sent.
- On a real home, with 4,000 characters of memory in the prompt, the smallest ask was 3,791 tokens (#104).

## Development

mote is a generic harness: it ships software and runs a business, for anyone. So nothing here names one company, one
product or one app that uses it: not in the code, the tests, the docs or a file name. An example uses a made-up name.
`python3 scripts/generic.py` checks it, and it runs in three places: the tests, CI, and the commit hook, which you
turn on once with `git config core.hooksPath .githooks`.

```
uv venv && uv pip install -e .                  # installs mote and nothing else
.venv/bin/python -m unittest discover tests     # offline, no model calls
MOTE_HOME=/tmp/scratch mote "hello"             # a throwaway home
```

249 tests, about 50 seconds. One of them fails when mote grows past 2,700 lines, and so does `python3 scripts/loc.py`
in CI.

Where the model is called. The loop speaks plain messages, and two files talk to a model API, over HTTPS with `urllib`:

- `mote/providers/anthropic.py` reads the key from `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`) and honours
  `ANTHROPIC_BASE_URL`. It also serves Vertex.
- `mote/providers/openai.py` talks to any server with the chat completions API.

How Vertex signs in. It uses Google's application default credentials and runs no other program. It looks, in order, at:

1. the file named by `GOOGLE_APPLICATION_CREDENTIALS`,
2. the file that `gcloud auth application-default login` writes,
3. the metadata server of a Google Cloud machine.

A user login works; other credential types are refused.

The tests:

| File | What it covers |
|---|---|
| `tests/test_replay.py` | The whole loop, against `tests/fake.py`, a provider that plays back scripted replies |
| `tests/test_anthropic.py` | That provider's request, stream reading and retries, against recorded event streams in `tests/streams/` |
| `tests/test_openai.py` | The same for the other provider, with streams written by hand |
| `tests/test_calendar.py` | The calendar, `mote serve` and a home with no git |
| `tests/test_adapter.py` | The example in `examples/adapter/` |
| `tests/test_telegram.py` | The Telegram plugin in `plugins/telegram/`, and that `mote <plugin>` runs a file the config names |
| `tests/test_webhook.py` | The webhook plugin in `plugins/webhook/`: which events start a run, and which do not |
| `tests/test_budget.py` | The count of lines |
