"""Any server that speaks the OpenAI chat completions API: OpenAI itself, or a local or hosted server
with the same shape. HTTPS and server-sent events on the standard library, like the Anthropic file.

This file only translates. The loop's blocks become chat messages on the way out, and the stream becomes
the loop's blocks on the way back. It has no opaque blocks: nothing here needs to come back unchanged.
"""
import http.client
import json
import os
import ssl
import time
import urllib.request

from . import RateLimited, Reply, StatusError, Unreachable
from .anthropic import RETRIES, NoRedirect, Provider as Anthropic, failure, pause, recoverable

URL = "https://api.openai.com/v1"
STOP = {"tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}  # anything else ends the turn


class Provider:
    name = "openai"
    send = Anthropic.send  # the same retries: 408, 409, 429, 5xx or a lost connection

    def __init__(self, cfg, opener=None, sleep=time.sleep):  # tests pass fakes
        self.open = opener or urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()), NoRedirect).open
        self.sleep = sleep

    def request(self, system, messages, tools, cfg, on_text, retry_after_text=False):
        # No max_tokens and no effort by default: the servers of this shape do not agree on their names or limits.
        body = {"model": cfg["model"], "messages": chat(system, messages), "stream": True,
                "stream_options": {"include_usage": True}}
        body.update(cfg.get("request") or {})  # what this server wants besides: reasoning_effort, max_completion_tokens
        if tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t.get("description", ""),
                "parameters": t.get("input_schema", {"type": "object"})}} for t in tools]
        key = os.environ.get(cfg.get("key") or "OPENAI_API_KEY")  # a local server needs none
        headers = {"content-type": "application/json", "user-agent": "mote",
                   **({"authorization": f"Bearer {key}"} if key else {})}
        url = (cfg.get("base_url") or os.environ.get("OPENAI_BASE_URL") or URL).rstrip("/") + "/chat/completions"
        shown = False

        def show(piece, thinking=False):
            nonlocal shown
            # A thought is not the reply: this file sends no thinking back, and the state keeps only the newest one,
            # so a break inside a thought costs nothing when the request is sent again. Flash models think before
            # every tool call, which is where their turns used to be lost whole.
            shown = shown or (bool(piece) and not thinking)
            on_text(piece, thinking)

        data = json.dumps(body).encode()
        for attempt in range(RETRIES + 1):
            with self.send(url, headers, data, RETRIES) as resp:
                try:
                    return accumulate(resp, show)
                except (OSError, http.client.HTTPException) as e:  # never retried: text may have been shown
                    raise Unreachable(f"the stream broke off: {e}") from e
                except (StatusError, RateLimited) as e:
                    # Replaying visible output duplicates it; a quiet job can discard that output.
                    if (shown and not retry_after_text) or attempt == RETRIES or not recoverable(e):
                        raise
            self.sleep(pause(attempt, {}))


def chat(system, messages):
    """The loop's messages as chat messages. A tool result becomes a `tool` message; an image the read tool
    returned follows as a user message, since a `tool` message holds text only."""
    out = [{"role": "system", "content": system}]
    for m in messages:
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        if m["role"] == "assistant":
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                     for b in blocks if b.get("type") == "tool_use"]
            text = "".join(b["text"] for b in blocks if b.get("type") == "text")
            if text or calls:
                out.append({"role": "assistant", "content": text or None, **({"tool_calls": calls} if calls else {})})
            continue
        parts = []
        for b in blocks:
            if b.get("type") == "tool_result":
                inner = b["content"] if isinstance(b["content"], list) else [{"type": "text", "text": str(b["content"])}]
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                            "content": "".join(x["text"] for x in inner if x.get("type") == "text") or "(see the image)"})
                parts += [part(x) for x in inner if x.get("type") == "image"]
            elif b.get("type") in ("text", "image"):
                parts.append(part(b))
        if parts:
            out.append({"role": "user", "content": parts[0]["text"] if len(parts) == 1 and "text" in parts[0] else parts})
    return out


def part(block):
    if block["type"] == "text":
        return {"type": "text", "text": block["text"]}
    source = block["source"]
    return {"type": "image_url", "image_url": {"url": source.get("url") or f"data:{source['media_type']};base64,{source['data']}"}}


def accumulate(lines, on_text):
    """The stream as one Reply. Tool calls arrive in pieces, keyed by their index."""
    text, calls, finish, usage = "", {}, None, {}
    for raw in lines:
        line = raw.decode().strip()
        if not line.startswith("data:"):
            continue
        if line[5:].strip() == "[DONE]":
            finish = finish or "stop"
            break
        e = json.loads(line[5:])
        if e.get("error"):
            err = e["error"]
            raise failure(int(err.get("code")) if str(err.get("code")).isdigit() else 500, err.get("message") or line)
        usage = e.get("usage") or usage  # the last chunk, with no choices
        for choice in e.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                text += delta["content"]
                on_text(delta["content"])
            if isinstance(thought := delta.get("reasoning_content") or delta.get("reasoning"), str):
                on_text(thought, True)  # shown in the state, and not kept: this file sends no thinking back
            for c in delta.get("tool_calls") or []:
                call = calls.setdefault(c.get("index", 0), {"id": "", "name": "", "arguments": ""})
                f = c.get("function") or {}
                call["id"] = c.get("id") or call["id"]
                call["name"] = call["name"] or f.get("name") or ""  # some servers repeat the whole name in every piece
                call["arguments"] += f.get("arguments") or ""
            finish = choice.get("finish_reason") or finish
    if finish is None:  # even a complete tool call can be part of a cut-off reply
        raise Unreachable("the stream broke off before the reply was complete")
    content, stop = [{"type": "text", "text": text}] if text else [], STOP.get(finish, "end")
    for i in sorted(calls):
        call = calls[i]
        try:
            args = json.loads(call["arguments"] or "{}")
        except ValueError:  # cut off inside the arguments: the loop must not run it
            args, stop = {}, "max_tokens"
        content.append({"type": "tool_use", "id": call["id"] or f"call_{i}", "name": call["name"], "input": args})
    if calls and stop == "end":  # some servers finish a tool call with "stop"
        stop = "tool_use"
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return Reply(content, stop, {"in": (usage.get("prompt_tokens") or 0) - cached, "out": usage.get("completion_tokens") or 0,
                                 "read": cached, "write": 0})
