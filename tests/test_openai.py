"""The OpenAI-compatible provider against a fake opener that serves chat completion streams. No network."""
import json
import os
import unittest
from unittest import mock

from mote import providers
from mote.providers.openai import Provider, chat
from test_anthropic import Broken, Opener, http_error

CFG = {"provider": "openai", "model": "gpt-test", "base_url": "", "compaction": "own", "max_tokens": 32000,
       "effort": "medium"}
TOOLS = [{"name": "read", "description": "Read a file.", "input_schema": {"type": "object", "properties": {}}}]
USAGE = {"prompt_tokens": 120, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 100}}


def stream(*deltas, finish="stop", usage=USAGE):
    chunks = [{"choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in deltas]
    chunks += [{"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}, {"choices": [], "usage": usage}]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def tool_call(index, id=None, name=None, arguments=""):
    return {"tool_calls": [{"index": index, **({"id": id} if id else {}),
                            "function": {**({"name": name} if name else {}), "arguments": arguments}}]}


def error_event(code=500):
    return f'data: {json.dumps({"error": {"code": code, "message": "Upstream stream ended before terminal chunk"}})}\n\n'


@mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test", "OPENAI_BASE_URL": ""})
class OpenAIProvider(unittest.TestCase):
    def request(self, *answers, messages=None, cfg=CFG, retry_after_text=False):
        self.opener, self.sleeps, streamed, self.thoughts = Opener(*answers), [], [], []
        p = Provider(cfg, opener=self.opener, sleep=self.sleeps.append)
        on_text = lambda piece, thinking=False: (self.thoughts if thinking else streamed).append(piece)
        return p.request("the prompt", messages or [{"role": "user", "content": "hi"}], TOOLS, cfg, on_text,
                         retry_after_text=retry_after_text), streamed

    def test_request_goes_out_as_chat_messages_with_function_tools(self):
        self.request(stream({"content": "ok"}))
        sent = self.opener.requests[0]
        self.assertEqual(sent["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(sent["headers"]["authorization"], "Bearer sk-test")
        self.assertEqual(sent["body"], {
            "model": "gpt-test", "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "system", "content": "the prompt"}, {"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "read", "description": "Read a file.",
                                                        "parameters": {"type": "object", "properties": {}}}}]})

    def test_request_fields_from_config_are_sent(self):
        self.request(stream({"content": "ok"}), cfg={**CFG, "request": {"reasoning_effort": "low"}})
        self.assertEqual(self.opener.requests[0]["body"]["reasoning_effort"], "low")

    def test_text_streams_and_usage_splits_cached_from_new_input(self):
        r, streamed = self.request(stream({"content": "Hel"}, {"content": "lo"}))
        self.assertEqual(streamed, ["Hel", "lo"])
        self.assertEqual(r, providers.Reply([{"type": "text", "text": "Hello"}], "end",
                                            {"in": 20, "out": 20, "read": 100, "write": 0}))

    def test_reasoning_is_streamed_as_thinking_and_is_not_in_the_reply(self):
        r, streamed = self.request(stream({"reasoning_content": "The user "}, {"reasoning_content": "greets."}, {"content": "Hello"}))
        self.assertEqual((self.thoughts, streamed), (["The user ", "greets."], ["Hello"]))
        self.assertEqual(r.content, [{"type": "text", "text": "Hello"}])
        self.request(stream({"reasoning": "Hm."}, {"reasoning": {"not": "text"}}, {"content": "Hi"}))  # the other name for it
        self.assertEqual(self.thoughts, ["Hm."])

    def test_tool_calls_are_joined_from_their_pieces(self):
        r, _ = self.request(stream({"content": "Reading."}, tool_call(0, "call_a", "read", '{"pa'),
                                   tool_call(0, arguments='th": "a.txt"}'), tool_call(1, "call_b", "read", '{"path": "b.txt"}'),
                                   finish="tool_calls"))
        self.assertEqual(r.stop, "tool_use")
        self.assertEqual(r.content, [{"type": "text", "text": "Reading."},
                                     {"type": "tool_use", "id": "call_a", "name": "read", "input": {"path": "a.txt"}},
                                     {"type": "tool_use", "id": "call_b", "name": "read", "input": {"path": "b.txt"}}])

    def test_a_server_that_repeats_the_name_in_every_piece_gets_it_once(self):
        r, _ = self.request(stream(tool_call(0, "call_a", "bash", ""), tool_call(0, "call_a", "bash", '{"cmd":'),
                                   tool_call(0, "call_a", "bash", ' "date"}'), finish="tool_calls"))
        self.assertEqual(r.content, [{"type": "tool_use", "id": "call_a", "name": "bash", "input": {"cmd": "date"}}])

    def test_a_server_that_ends_a_tool_call_with_stop_still_gets_it_run(self):
        self.assertEqual(self.request(stream(tool_call(0, "c", "read", "{}"), finish="stop"))[0].stop, "tool_use")

    def test_a_call_cut_off_inside_its_arguments_is_not_run(self):
        r, _ = self.request(stream(tool_call(0, "c", "read", '{"path": "a'), finish="length"))
        self.assertEqual((r.stop, r.content[0]["input"]), ("max_tokens", {}))
        r, _ = self.request(stream(tool_call(0, "c", "read", '{"path": "a'), finish="tool_calls"))
        self.assertEqual(r.stop, "max_tokens")

    def test_stop_reasons(self):
        for finish, stop in (("stop", "end"), ("length", "max_tokens"), ("content_filter", "refusal")):
            self.assertEqual(self.request(stream({"content": "x"}, finish=finish))[0].stop, stop)

    def test_history_with_tool_use_and_results_becomes_assistant_and_tool_messages(self):
        history = [
            {"role": "user", "content": "read both"},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": "s"},
                                              {"type": "text", "text": "On it."},
                                              {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "a"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": [
                    {"type": "text", "text": "a picture"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}]}]},
        ]
        self.assertEqual(chat("sys", history)[1:], [
            {"role": "user", "content": "read both"},
            {"role": "assistant", "content": "On it.", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a"}'}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "a picture"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}]}])

    def test_base_url_from_config_and_no_key_for_a_local_server(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            self.request(stream({"content": "ok"}), cfg={**CFG, "base_url": "http://localhost:11434/v1/"})
        sent = self.opener.requests[0]
        self.assertEqual(sent["url"], "http://localhost:11434/v1/chat/completions")
        self.assertNotIn("authorization", sent["headers"])

    def test_errors_and_retries_are_the_shared_ones(self):
        r, _ = self.request(http_error(529), stream({"content": "ok"}))
        self.assertEqual((r.content[0]["text"], len(self.sleeps)), ("ok", 1))
        with self.assertRaises(providers.AuthError):
            self.request(http_error(401, "bad key"))
        with self.assertRaises(providers.StatusError):
            self.request(*[error_event("server_error")] * 3)

    def test_recoverable_error_events_before_text_are_retried(self):
        for code in (408, 409, 429, 500, 529, "server_error"):
            with self.subTest(code=code):
                r, streamed = self.request(error_event(code), stream({"content": "ok"}))
                self.assertEqual((r.content, streamed), ([{"type": "text", "text": "ok"}], ["ok"]))
                self.assertEqual((len(self.opener.requests), len(self.sleeps)), (2, 1))
                self.assertEqual(self.opener.requests[0], self.opener.requests[1])

    def test_repeated_error_events_stop_after_two_retries(self):
        with self.assertRaises(providers.StatusError) as error:
            self.request(error_event(), error_event(), error_event(), stream({"content": "unused"}))
        self.assertEqual(error.exception.status, 500)
        self.assertEqual((len(self.opener.requests), len(self.sleeps)), (3, 2))

    def test_nonrecoverable_error_events_are_not_retried(self):
        for code, kind in ((400, providers.StatusError), (401, providers.AuthError), (403, providers.StatusError)):
            with self.subTest(code=code), self.assertRaises(kind):
                self.request(error_event(code), stream({"content": "unused"}))
            self.assertEqual((len(self.opener.requests), self.sleeps), (1, []))

    def test_error_events_after_text_are_not_retried(self):
        raw = f'data: {json.dumps({"choices": [{"delta": {"content": "Hello"}}]})}\n\n' + error_event()
        with self.assertRaises(providers.StatusError):
            self.request(raw, stream({"content": "unused"}))
        self.assertEqual((len(self.opener.requests), self.sleeps), (1, []))

    def test_an_error_event_inside_a_thought_is_retried(self):
        # A thought is not the reply: it is not sent back and the newest one replaces the rest, so the request can be
        # sent again whole. Flash models think before every tool call, which is where their whole turns were lost.
        for delta in ({"reasoning_content": "Thinking"}, {"reasoning": "Thinking"}):
            with self.subTest(delta=delta):
                raw = f'data: {json.dumps({"choices": [{"delta": delta}]})}\n\n' + error_event()
                r, streamed = self.request(raw, stream({"content": "ok"}))
                self.assertEqual((r.content, streamed), ([{"type": "text", "text": "ok"}], ["ok"]))
                self.assertEqual((len(self.opener.requests), len(self.sleeps)), (2, 1))
                self.assertEqual(self.thoughts, ["Thinking"])  # the retry returns text, so the thought is not repeated

    def test_a_quiet_job_can_retry_an_error_after_text(self):
        raw = 'data: {"choices": [{"delta": {"content": "discarded"}}]}\n\n' + error_event()
        r, _ = self.request(raw, stream({"content": "ok"}), retry_after_text=True)
        self.assertEqual(r.content, [{"type": "text", "text": "ok"}])
        self.assertEqual((len(self.opener.requests), len(self.sleeps)), (2, 1))

    def test_partial_tool_calls_from_a_failed_attempt_are_discarded(self):
        raw = f'data: {json.dumps({"choices": [{"delta": tool_call(0, "old", "read", "{")}]})}\n\n' + error_event()
        r, _ = self.request(raw, stream(tool_call(0, "new", "read", '{"path": "a"}'), finish="tool_calls"))
        self.assertEqual(r.content, [{"type": "tool_use", "id": "new", "name": "read", "input": {"path": "a"}}])

    def test_a_reset_discards_the_partial_call_and_retries_only_the_request(self):
        raw = stream(tool_call(0, "old", "read", "{")).split("\n\n")[0] + "\n\n"
        r, _ = self.request(Broken(raw.encode()), stream(tool_call(0, "new", "read", '{}'), finish="tool_calls"))
        self.assertEqual(r.content, [{"type": "tool_use", "id": "new", "name": "read", "input": {}}])
        self.assertEqual(self.opener.requests[0]["body"], self.opener.requests[1]["body"])
        self.assertEqual(len(self.sleeps), 1)

    def test_a_quiet_job_can_retry_a_reset_after_text(self):
        r, _ = self.request(Broken(stream({"content": "partial"}).encode()), stream({"content": "complete"}),
                            retry_after_text=True)
        self.assertEqual(r.content, [{"type": "text", "text": "complete"}])

    def test_resets_stop_at_the_retry_limit(self):
        with self.assertRaises(providers.Unreachable):
            self.request(Broken(), Broken(), Broken())
        self.assertEqual((len(self.opener.requests), len(self.sleeps)), (3, 2))

    def test_a_broken_connection_after_text_is_not_retried(self):
        with self.assertRaises(providers.Unreachable):
            self.request(Broken(stream({"content": "Hello"}).encode()), stream({"content": "unused"}))
        self.assertEqual((len(self.opener.requests), self.sleeps), (1, []))

    def test_get_picks_the_provider(self):
        self.assertEqual(providers.get(CFG).name, "openai")


if __name__ == "__main__":
    unittest.main()
