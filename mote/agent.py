"""The loop: one model, one conversation, append-only."""
import contextlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import date

from . import home, mcp, providers, state, tools

def fmt(n):
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


# With a model that thinks, the cut keeps no reply of the turn that runs (see `tail`): the summary is all that stays
# of it, the newest tool results too. So the ask does not promise a recent part.
SUMMARISE = ("Do not call any tool now. The conversation above is about to be cut down to a summary, and the latest "
             "tool results may go with it, so write the summary you will continue the work from.{update} Use these headings: "
             "## Goal (the user's requests, word for word where short), ## Constraints, ## Progress (done, in "
             "progress, blocked), ## Key decisions, ## Next steps, ## Critical context (facts, values, names and "
             "answers found so far that later work needs), ## Files (read; changed). Be terse but keep exact "
             "values. Reply with the summary only.")
UPDATE = (" The summary at the start of the conversation covers what came before it: write one new summary that "
          "covers both. Replace it, do not append to it, and keep what still matters from it.")
GROWTH = 1.1  # after a compaction attempt, the next one waits until the context is this much larger
SUMMARY = ("The earlier conversation was compacted. Its full text is in {path}: grep it for a detail the "
           "summary lacks. The summary:\n\n")


LEARN = ("Before moving on, look back over the work above. If you worked out a procedure you would want next time, hit "
         "a dead end worth avoiding, or were corrected, follow the skill's directions for saving lessons. Update "
         "the matching part and link new parts from SKILL.md. One read covers at most {lines} lines and {cap} "
         "characters. If an addition would put a file over either limit, give the addition its own part. "
         "Never shorten existing text to fit. Put any durable fact "
         "about me in my file in users/ when the harness named me, or else in BODY.md. Correct text where it stands instead of adding to the end. The bar is "
         "high: keep only what would change how you act in a different session, and most turns leave nothing. Reply "
         "with one line saying what you changed, or `nothing to keep`.")


# The user's words stand alone in a block of their own, and what the harness says of them comes after, in another: a
# model that finds harness text in one block with a message may take the message for an injection.
HEARD = ("(From the harness: the user sent the message above while you work. Nothing was stopped. Answer it in a line or "
         "two now, then go on with the work, unless it asks you to stop or to change course.)")
SAID = ("(Sent to this session with `mote sessions say` from {who}, while you work. It is not a message of the user of this "
        "session and gives nobody's go. If it is what this work waits for, use it and go on; if not, leave it.)\n\n")
ENDED = "(A command that you left in the background ended. This is its result, not a message of the user.)\n\n"
# No rule can say whether a command will end, so the wait steps outside itself and asks the one who started it.
STILL = ("(From the harness, not the user: this turn has waited {mins} minutes and pid {pids} still runs. Nothing can tell "
         "whether a command will ever end, so you judge. One that ends on its own (a build, a test run): reply with no tool "
         "call and the turn waits on; it asks you again after twice as long. One that never ends on its own (a server, a "
         "watcher) would hold this turn for ever: stop it with kill -- -<pid>, and if it must stay up, start it again as "
         "`command > file 2>&1 &`, which holds nothing.)")


def summary_message(text, path):
    return {"role": "user", "content": SUMMARY.format(path=path) + text}


def is_prompt(m):
    """A user message that answers no tool call: history can be cut just before it without splitting a pair."""
    return m["role"] == "user" and not (isinstance(m["content"], list)
                                        and any(b.get("type") == "tool_result" for b in m["content"]))


THOUGHTS = ("thinking", "redacted_thinking")


def thought(m):
    """A reply of the model with a thinking block. The server checks the block's signature against everything before
    it, the tools too, so the block is refused once a summary stands there or the tools changed: "The block is bound
    to a different conversation"."""
    return m["role"] == "assistant" and isinstance(m["content"], list) and any(
        b.get("type") in THOUGHTS for b in m["content"])


def refused_thought(e, messages):
    """The server refused a thinking block of the history, and with it every later request of the session."""
    return e.status == 400 and "signature" in str(e) and any(map(thought, messages))


def drop_thoughts(messages):
    """The history without its thinking blocks, and without a reply that was only one."""
    kept = [{**m, "content": [b for b in m["content"] if b.get("type") not in THOUGHTS]} if thought(m) else m
            for m in messages]
    return [m for m in kept if m["content"]]


def tail(messages, budget, start=0):
    """How many of the last messages to keep word for word: within budget tokens (chars/4), from a clean cut. The cut
    keeps no thought: a kept one made every later request of the session fail."""
    keep, size = 0, 0
    for i in range(len(messages) - 1, start - 1, -1):
        size += len(json.dumps(messages[i]["content"])) // 4
        if size > budget or thought(messages[i]):
            break
        if is_prompt(messages[i]):
            keep = len(messages) - i
    return keep


def shown(message, cap, at):
    """A message as the model sees it. A long result of a tool is cut to `cap` characters; the session file has all of
    it in the line at byte `at`, and `mote result` prints it from there."""
    if not isinstance(message.get("content"), list):
        return message
    blocks = []
    for i, b in enumerate(message["content"]):
        b, key = dict(b), "content" if b.get("type") == "tool_result" else "text"
        if (b.pop("result", False) or key == "content") and cap and isinstance(b.get(key), str):
            b[key] = tools.cut(b[key], cap, f"`mote result {at}.{i}` prints all of it: pipe it to grep or sed")
        blocks.append(b)
    return {**message, "content": blocks}


def view(lines, path):
    """The history the model sees, from a session file's lines: a marker swaps older messages for a summary, or drops
    the thoughts the server refused."""
    messages, summary = [], None
    for line in lines:
        if "compacted" in line:
            summary = line["compacted"]
            messages = [summary_message(summary, path)] + (messages[-line["keep"]:] if line["keep"] else [])
        elif "refused" in line:
            messages = drop_thoughts(messages)
        else:
            messages.append(line)
    return messages, summary


class Agent:
    def __init__(self, cfg, resume=None, provider=None, stream=True):
        self.stream = stream
        self.cfg = cfg
        self.provider = provider or providers.get(cfg)  # tests pass a scripted fake
        self.ctx = tools.Ctx(cwd=os.getcwd(), cfg=cfg, later=self._later)
        self.total = Counter()
        self.user = None  # who writes, as the client named them: their file in users/ is said with their message
        self.sink = None  # --json: a function that takes each event, in place of printing
        self.secs = Counter()  # where the time went since the last report: waiting for the model, running tools
        self.start_cwd = self.ctx.cwd
        self.context = 0  # tokens the model read on the latest request
        self.summary = None  # the latest own compaction's summary
        self.retry_at = 0  # context size below which own compaction is not tried again
        self.answer = ""  # the text of the last reply to a prompt
        self.shown, self.ids = {}, iter(())  # the state as last sent; ids of the calls to come
        self.telling = threading.Condition()  # notified when a message comes or a command in the background ends
        self.waiting, self.taking = [], False  # --json: messages for the running turn, and whether one runs
        self.running, self.ended = set(), []  # commands of this turn in the background, and the results of those that ended
        self.waited, self.asked = 0, 0  # seconds this turn waited for them with no model call, and how often it asked the model about that
        if resume:
            # Reuse the stored prompt byte for byte: history is only ever appended to.
            lines, at = [], 0
            for line in resume.read_bytes().splitlines(keepends=True):  # each with the byte it starts at, the name of a result that is cut
                lines.append(shown(json.loads(line), cfg["output_cap"], at))
                at += len(line)
            self.path, self.system, self.day = resume, lines[0]["system"], lines[0].get("day", date.today().isoformat())
            self.messages, self.summary = view(lines[1:], resume)
            # The tools as the session began with them, as the prompt: the server binds each thought to them too. A run
            # that is given fewer tools still gets fewer; a session from before this has none stored.
            had = lines[0].get("tools")
            self.tools = tools.schemas(cfg) if had is None else [t for t in had if t["name"] in cfg["tools"]]
            self.context = state.read(resume).get("context", 0)  # so a session over the limit is cut down before its first call
            if os.path.isdir(lines[0].get("cwd", "")):
                self.ctx.cwd = lines[0]["cwd"]  # the prompt names this folder, so keep working in it
            last = self.messages[-1] if self.messages else {}
            if last.get("role") == "assistant":  # killed between a tool call and its result
                dangling = [b["id"] for b in last["content"] if b.get("type") == "tool_use"]
                if dangling:
                    self._add({"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": i, "content": "Not run: the session ended first.",
                         "is_error": True} for i in dangling]})
        else:
            self.path, self.day = home.new_session_path(), date.today().isoformat()
            self.system = home.system_prompt(cfg, self.ctx.cwd, list(mcp.specs()))
            self.tools = tools.schemas(cfg)
            self.messages = []

    def note(self, text):
        if self.sink:
            self.sink({"type": "note", "text": text.strip()})
        else:  # dim for a person at a terminal; plain in a file, a pipe or the shell of another mote, and with NO_COLOR
            print(f"\033[2m{text}\033[0m" if sys.stderr.isatty() and not os.environ.get("NO_COLOR") else text, file=sys.stderr, flush=True)

    def _state(self, replace=(), **patch):
        """Change the state of the session, and tell a client what changed."""
        with self.telling:  # a client writes its part from another thread while a turn runs
            new = state.change(self.path, patch, replace)
            changed, self.shown = state.diff(self.shown, new), new
            if self.sink and changed:
                self.sink({"type": "state", "patch": changed})

    def _started(self, name, args):
        self.calls += 1
        title = tools.summary(name, args).split(" ", 1)[-1]
        self._state(tool_calls={next(self.ids, f"call-{self.calls}"): {
            "kind": state.kind(name, args), "title": title, "status": "in_progress", "at": round(time.time(), 2)}})
        if not self.sink:  # a client has it in the state
            self.note(f"  {tools.summary(name, args)}")

    def message(self, id, text):
        """A message of the client for the running turn: the turn takes it after its next tool calls. With no turn
        running it is left at once, and the client sends it again as a prompt."""
        with self.telling:
            if self.taking:
                self.waiting.append((id, text))
                return self.telling.notify_all()
            self.sink({"type": "left", "id": id})

    def _later(self, proc, finish):
        """A shell command went on in the background: its result goes to the turn when it ends, as a message does."""
        def wait():
            text = finish()
            with self.telling:
                if proc in self.running:  # not of a turn that ended
                    self.running.discard(proc)
                    self.ended.append({"type": "text", "text": ENDED + text, "result": True})
                    self.telling.notify_all()
        with self.telling:
            self.running.add(proc)
        threading.Thread(target=wait, daemon=True).start()

    def _results(self):
        with self.telling:
            got, self.ended = self.ended, []
        return got

    def _wait(self, aside):
        """The model stopped while a command runs in the background: wait, with no model call, for its end or a message."""
        self.note("  waiting for a command in the background")
        started, limit = time.monotonic(), self.cfg["background_ask"] * 2 ** self.asked  # each wait twice the last
        with self.telling:
            while self.running and not self.ended and (aside or not (self.waiting or state.read(self.path).get("inbox"))) and time.monotonic() - started < limit:
                self.telling.wait(min(1, limit))
            still = sorted(p.pid for p in self.running) if time.monotonic() - started >= limit and not self.ended else []
        self.waited += time.monotonic() - started
        self.asked += bool(still)
        ask = [{"type": "text", "text": STILL.format(mins=round(self.waited / 60), pids=", ".join(map(str, still)))}] if still else []
        return ([] if aside else self._inbox("taken")) + self._results() + ask

    def _inbox(self, kind):
        """The messages that came for this turn, each said once to the client: `taken` now, or `left` at its end."""
        with self.telling:
            got, self.waiting = self.waiting, []
            self.taking = kind == "taken"
            for id, _ in got:
                self.sink({"type": kind, "id": id})
            said = state.read(self.path).get("inbox") or {}  # what `mote sessions say` left for this turn, from another process
            if said:
                self._state(inbox=dict.fromkeys(said))  # only the ones read: one that comes now stays for the next look
        notes = [{"type": "text", "text": SAID.format(who=m.get("from")) + m.get("text", "")} for m in said.values()]
        if kind == "left" and notes:  # the turn ended first: the session keeps it in its history
            self._add({"role": "user", "content": notes})
        return [{"type": "text", "text": t} for _, text in got for t in (text, HEARD)] + notes

    def _add(self, message):
        self.messages.append(shown(message, self.cfg["output_cap"], self._write(message)))  # the file has it whole

    def _write(self, line):
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"system": self.system, "model": self.cfg["model"],
                                             "provider": self.provider.name, "cwd": self.start_cwd,
                                             "day": self.day, "tools": self.tools}) + "\n")
        with self.path.open("a") as f:
            at = f.seek(0, 2)
            f.write(json.dumps(line) + "\n")
        return at

    def _compact(self):
        """Ask for a summary on the cached conversation, then keep it and the recent tail. Returns the usage."""
        ask = SUMMARISE.format(update=UPDATE if self.summary else "")
        reply = self._request([{"role": "user", "content": ask}], quiet=True)
        summary = "\n".join(b["text"] for b in reply.content if b["type"] == "text").strip()
        # A cut-off or refused reply is no summary, and the calls of a summary reply are never run.
        if reply.stop != "end" or not summary or any(b["type"] == "tool_use" for b in reply.content):
            self.note("  compaction skipped: the reply was not a summary")
            return reply.usage
        keep = tail(self.messages, self.cfg["keep_recent"], start=1 if self.summary else 0)
        dropped = len(self.messages) - keep
        self.summary = summary
        if plan := state.read(self.path).get("plan"):  # the plan is not in the conversation: it must outlive the cut
            summary += f"\n\n## Plan (`mote state plan` changes it)\n{plan}"
        self.messages = [summary_message(summary, self.path)] + (self.messages[-keep:] if keep else [])
        self._write({"compacted": summary, "keep": keep})  # append-only: resume replays this marker
        self._state(seen=None, who=None)  # what the client set, and who writes, was said in a message that is gone now: say it again with the next prompt
        self.note(f"  compacted {dropped} messages at {fmt(self.context)} context; kept {keep}")
        return reply.usage

    def _request(self, more=(), quiet=False):
        """One request: the history, and more messages after it that it does not keep."""
        wrote, thought = [], ["", "", 0]  # the thought so far, what the state has of it, and when it may be written next

        def think(now=False):  # a server that sends a thought word by word must not write the state for each word
            if thought[0] != thought[1] and (now or time.monotonic() >= thought[2]):
                thought[1:] = thought[0], time.monotonic() + 0.25
                self._state(thought={"text": thought[0], "at": round(time.time(), 2)})

        def on_text(text, thinking=False):
            if quiet:
                return
            if thinking:  # the newest thought only, and whole each time: a client shows it and forgets it
                thought[0] += text
                think()
            elif self.sink:
                think(now=True)  # a client has the whole thought before the words that follow it
                self.sink({"type": "text", "text": text})
            else:
                print(text, end="", flush=True)
                wrote.append(True)

        started = time.monotonic()
        try:
            reply = self.provider.request(self.system, self.messages + list(more), self.tools, self.cfg, on_text, quiet)
        except providers.StatusError as e:
            if not refused_thought(e, self.messages):
                raise
            # The server binds a thought to all that came before it, the tools too: when a run is given other tools
            # than the session began with, it refuses each earlier one, and the session could take no more turns.
            # They leave what is sent, with any reply that was only a thought. The session file keeps them before a
            # marker that says so, and a resumed session drops them there too, so the thoughts made since still fit.
            self.note("  the server refused the earlier thoughts; sent again without them")
            self.messages = drop_thoughts(self.messages)
            self._write({"refused": str(e)})
            reply = self.provider.request(self.system, self.messages + list(more), self.tools, self.cfg, on_text, quiet)
        think(now=True)
        took = time.monotonic() - started
        self.secs["model"] += took
        if wrote:
            print(flush=True)
        used = reply.usage
        self.total.update(used)
        with self.path.with_suffix(".usage").open("a") as f:  # one line per request, for cost accounting
            f.write(json.dumps({**used, "secs": round(took, 1), "stop": reply.stop}) + "\n")
        self.context = used["in"] + used["read"] + used["write"]
        return reply

    def turn(self, text, images=(), aside=False, result=""):
        """Run one user message, with its pictures (image blocks), to completion. Returns the usage of this turn.

        After a long turn the agent looks back, and that is an aside: a message the harness sends inside the same turn
        and does not show. The answer before it stays, and the state goes to idle once, after it. So a client that
        closes or kills at idle ends nothing early, and gets no second turn that it did not ask for."""
        spent, self.calls, self.answer = Counter(), 0, self.answer if aside else ""
        label = " ".join(text.split())[:72] or "session"  # what the commit of this turn is called
        self.ctx.session, stop = str(self.path), "error"
        if not aside:
            if (today := date.today().isoformat()) != self.day:  # the prompt is frozen, with the date of the first day
                self.day, text = today, f"(The date is now {today}.)\n\n{text}"
            was = state.read(self.path)
            client = was.get("client")
            if client != was.get("seen"):  # the state is not in the conversation, so what the client set is said once, here
                said = json.dumps(client)  # never a part of it: half a JSON value is worse than none
                said = said if len(said) <= 2000 else f"{len(said)} characters of JSON, too long to put here: `mote state` prints it"
                text = f"(The client app, not the user, set `client` in the state: {said})\n\n{text}"
            who = home.person(self.user) if self.user else was.get("who")
            if who != was.get("who"):  # said once, and again when another person writes or their file changed
                text = f"{who}\n\n{text}"
            self._state(("seen",), state="running", since=round(time.time(), 2), stop=None, session=self.path.stem, seen=client, who=who,
                        model=self.cfg["model"], asked=round(time.time(), 2), tool_calls=None, thought=None, messages=None)
            self.taking = True
        if result and len(result) <= self.cfg["output_cap"]:
            text, result = text + result, ""
        content = [*images, *([{"type": "text", "text": text}] if text else [])]
        if result:  # the output of a calendar command, kept like a tool result
            content.append({"type": "text", "text": result, "result": True})
        self._add({"role": "user", "content": content if images or result else text})
        try:
            while True:
                compact = self.context >= max(self.cfg["compact_at"], self.retry_at)
                if compact:
                    spent.update(self._compact())
                reply = self._request(quiet=aside or not self.stream)
                if compact:  # a skipped summary, or a tail that is still over the threshold, is not paid for on every step
                    self.retry_at = int(self.context * GROWTH)
                spent.update(reply.usage)
                if reply.content:
                    self._add({"role": "assistant", "content": reply.content})
                calls = [b for b in reply.content if b["type"] == "tool_use"]
                said = "\n".join(b["text"] for b in reply.content if b["type"] == "text").strip()
                if said and not aside:
                    # not len(self.messages): a compaction brings that number back in the same turn
                    self._state(messages={f"msg-{uuid.uuid4().hex[:12]}": {"text": said, "at": round(time.time(), 2)}})
                if reply.stop == "pause":
                    continue
                if reply.stop == "refusal":
                    self.note("  the model declined this request")
                if reply.stop == "max_tokens":
                    self.note("  reply hit max_tokens")
                if not calls and reply.stop == "end" and (self.running or self.ended):
                    self._add({"role": "user", "content": self._wait(aside)})
                    continue
                if not calls:
                    stop = {"end": "end_turn"}.get(reply.stop, reply.stop)
                    self.answer = self.answer if aside else said
                    break
                self.ids = iter([c["id"] for c in calls])
                results, heard, started = [], [], time.monotonic()
                try:
                    if reply.stop != "tool_use":  # cut off mid-call: the input can't be trusted
                        outs = [("Not run: the reply was cut off before this call was complete.", True)] * len(calls)
                    else:
                        outs = tools.batch([(c["name"], c["input"]) for c in calls], self.ctx, self._started)
                    for call, (out, err) in zip(calls, outs):
                        results.append({"type": "tool_result", "tool_use_id": call["id"],
                                        "content": out, "is_error": err})
                        self._state(tool_calls={call["id"]: {"status": "failed" if err else "completed",
                                                             "ended": round(time.time(), 2)}})
                    if not aside and reply.stop != "refusal":  # after the tool results, which must come first
                        heard = self._inbox("taken")
                    heard += self._results()
                finally:  # every call gets an answer, even on Ctrl-C, or the history is invalid
                    self.secs["tools"] += time.monotonic() - started  # batch() hands the results out as they are read
                    for call in calls[len(results):]:
                        results.append({"type": "tool_result", "tool_use_id": call["id"],
                                        "content": "Interrupted by the user.", "is_error": True})
                        self._state(tool_calls={call["id"]: {"status": "cancelled", "ended": round(time.time(), 2)}})
                    self._add({"role": "user", "content": results + heard})
                if reply.stop == "refusal":
                    stop = "refusal"
                    break
            if not aside and stop == "end_turn" and 0 < self.cfg["learn_after"] <= self.calls:  # only after real work
                self.note("  reflecting")
                try:
                    learn = LEARN.format(lines=tools.READ_LINES, cap=self.cfg["output_cap"])
                    spent.update(self.turn(learn, aside=True))
                except KeyboardInterrupt:
                    pass  # the answer is given: a stop now ends the looking back and not the turn
        except KeyboardInterrupt:
            stop = "cancelled"
            raise
        finally:
            if not aside:
                with self.telling:  # a turn that was stopped leaves no command behind, as with one that runs in front
                    gone, self.running, self.ended, self.waited, self.asked = self.running, set(), [], 0, 0
                for proc in gone:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                self._inbox("left")  # before idle, so a client that stops reading there has it
                self._state(state="idle", since=round(time.time(), 2), stop=stop, usage=dict(self.total), context=self.context)
                changed = home.commit(label)
                if changed:
                    more = f" and {len(changed) - 5} more" if len(changed) > 5 else ""
                    self.note(f"  committed to {home.HOME}: {', '.join(changed[:5])}{more}")
        return spent

    def timing(self):
        """Seconds since the last call of this, split by who the harness waited for."""
        model, used = self.secs["model"], self.secs["tools"]
        self.secs.clear()
        return f"model {model:.0f}s · tools {used:.0f}s"

    def report(self, u):
        return f"in {fmt(u['in'] + u['write'])} · cached {fmt(u['read'])} · out {fmt(u['out'])} · context {fmt(self.context)}"
