"""The Anthropic provider against a fake opener that serves recorded event streams. No network."""
import email.message
import io
import json
import os
import ssl
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

from mote import providers
from mote.providers import anthropic
from mote.providers.anthropic import Provider

STREAMS = Path(__file__).parent / "streams"
CFG = {"provider": "anthropic", "model": "claude-opus-5-5", "max_tokens": 32000, "effort": "medium",
       "compact_at": 100000}
ENV = {"ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": ""}


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def error_event(kind, message):
    """A stream whose only event is an error: what a gateway sends when it gives up mid-request."""
    return sse({"type": "error", "error": {"type": kind, "message": message}})


def message(blocks, stop="tool_use", usage=None):
    """A stream that sends each block whole in its start event, but text as a delta, as the API does."""
    usage = usage or {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 30,
                      "cache_creation_input_tokens": None}
    events = []
    for i, b in enumerate(blocks):
        events.append({"type": "content_block_start", "index": i, "content_block": {**b, "text": ""} if "text" in b else b})
        if "text" in b:
            events.append({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b["text"]}})
    return sse({"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant",
                                                     "content": [], "stop_reason": None, "usage": {}}},
               *events,
               {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": usage},
               {"type": "message_stop"})


BLOCKS = [{"type": "thinking", "thinking": "look first", "signature": "c2ln"},
          {"type": "text", "text": "Reading it."},
          {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"path": "pyproject.toml"}}]

# A real usage object of a request in which the API compacted: the top level counts the final pass only.
COMPACTED = {"input_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 57496, "output_tokens": 190,
             "iterations": [
                 {"type": "compaction", "input_tokens": 46, "cache_creation_input_tokens": 11546,
                  "cache_read_input_tokens": 45950, "output_tokens": 928},
                 {"type": "message", "input_tokens": 2, "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 57496, "output_tokens": 190}]}


def http_error(status, message="nope", headers=()):
    h = email.message.Message()
    for k, v in headers:
        h[k] = v
    body = json.dumps({"type": "error", "error": {"type": "x", "message": message}}).encode()
    return urllib.error.HTTPError("https://api.anthropic.com/v1/messages", status, "status", h, io.BytesIO(body))


class Broken(io.BytesIO):
    """A stream that loses its connection after its first lines."""
    def __iter__(self):
        yield from self.readlines()[:6]
        raise ConnectionResetError("reset by peer")


class Opener:
    """Plays back one answer per request: event text, an exception, or a response object."""
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, req, timeout):
        self.requests.append({"url": req.full_url, "headers": {k.lower(): v for k, v in req.header_items()},
                              "body": json.loads(req.data), "timeout": timeout})
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a if isinstance(a, io.IOBase) else io.BytesIO(a.encode())


@mock.patch.dict(os.environ, ENV)
class AnthropicProvider(unittest.TestCase):
    def setUp(self):
        self.sleeps = []

    def provider(self, *answers, cfg=CFG):
        self.opener = Opener(*answers)
        return Provider(cfg, opener=self.opener, sleep=self.sleeps.append)

    def request(self, *answers, cfg=CFG, provider=None):
        streamed, self.thoughts = [], []
        p = provider or self.provider(*answers, cfg=cfg)
        r = p.request("the prompt", [{"role": "user", "content": "hi"}], [{"name": "read"}], cfg,
                      lambda piece, thinking=False: (self.thoughts if thinking else streamed).append(piece))
        return r, streamed

    def body(self, n=0):
        return self.opener.requests[n]["body"]

    # The request

    def test_request_body_is_unchanged(self):
        self.request(message(BLOCKS))
        self.assertEqual(self.body(), {
            "model": "claude-opus-5-5",
            "max_tokens": 32000,
            "system": [{"type": "text", "text": "the prompt", "cache_control": {"type": "ephemeral"}}],
            "tools": [{"name": "read"}],
            "messages": [{"role": "user", "content": "hi"}],
            "cache_control": {"type": "ephemeral"},
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "medium"},
            "stream": True,
        })
        req = self.opener.requests[0]
        self.assertEqual(req["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(req["headers"]["anthropic-version"], "2026-10-21")
        self.assertNotIn("anthropic-beta", req["headers"])  # no beta: the loop compacts, and a refusal stands
        self.assertEqual((req["headers"]["x-api-key"], req["timeout"]), ("sk-test", 600))
        self.assertNotIn("authorization", req["headers"])

    def test_auth_token_base_url_and_no_credentials(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "tok",
                                          "ANTHROPIC_BASE_URL": "http://localhost:8080/"}):
            self.request(message(BLOCKS))
        req = self.opener.requests[0]
        self.assertEqual(req["url"], "http://localhost:8080/v1/messages")
        self.assertEqual(req["headers"]["authorization"], "Bearer tok")
        self.assertNotIn("x-api-key", req["headers"])
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}):
            with self.assertRaises(providers.AuthError):
                self.request(message(BLOCKS))

    def test_unknown_provider_or_missing_project_fails_with_one_line(self):
        with self.assertRaises(SystemExit) as e:
            providers.get({**CFG, "provider": "bedrock"})
        self.assertEqual(str(e.exception), "mote: provider 'bedrock' is not supported; "
                                           "set \"provider\" to \"anthropic\", \"vertex\" or \"openai\" in config.json")
        with self.assertRaises(SystemExit) as e:
            providers.get({**CFG, "provider": "vertex", "vertex_project": ""})
        self.assertEqual(str(e.exception), "mote: Vertex needs \"vertex_project\" in config.json")

    # The stream

    def test_reply_becomes_plain_blocks(self):
        r, streamed = self.request(message(BLOCKS))
        self.assertEqual(r.content, BLOCKS)
        self.assertEqual((r.stop, r.usage), ("tool_use", {"in": 100, "out": 20, "read": 30, "write": 0}))
        self.assertEqual(streamed, ["Reading it."])

    def test_recorded_real_stream(self):
        r, streamed = self.request((STREAMS / "real_tool_call.sse").read_text())
        raw = (STREAMS / "real_tool_call.sse").read_text()
        sig = json.loads(next(line[6:] for line in raw.splitlines() if "signature_delta" in line))["delta"]["signature"]
        self.assertEqual(r.content[0], {"type": "thinking", "thinking": "", "signature": sig})  # byte for byte
        self.assertEqual(r.content[1]["text"], "".join(streamed))
        self.assertTrue(streamed[0] and len(streamed) > 3)
        self.assertEqual(r.content[2], {"type": "tool_use", "id": "toolu_01recorded", "name": "bash",
                                        "input": {"cmd": "python3 -c \"print(9.11 > 9.9)\""},
                                        "caller": {"type": "direct"}})
        self.assertEqual((r.stop, r.usage), ("tool_use", {"in": 4, "out": 150, "read": 0, "write": 931}))

    def test_thinking_tool_json_and_redacted_thinking(self):
        r, streamed = self.request((STREAMS / "tool.sse").read_text())
        self.assertEqual(r.content, [
            {"type": "thinking", "thinking": "The user wants the file. ü \"quoted\"", "signature": "EqQBCkYIBxgCKkBzK+/x9=="},
            {"type": "text", "text": "Reading it."},
            {"type": "tool_use", "id": "toolu_02", "name": "read", "input": {"path": "pyproject.toml", "limit": None}},
            {"type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix/LafPsn4aDFIT"}])
        self.assertEqual(streamed, ["Reading ", "it."])
        self.assertEqual("".join(self.thoughts), r.content[0]["thinking"])  # the thinking is streamed apart from the text
        self.assertGreater(len(self.thoughts), 1)
        self.assertEqual((r.stop, r.usage), ("tool_use", {"in": 12, "out": 87, "read": 300, "write": 1500}))

    def test_unknown_blocks_deltas_and_events_pass_through(self):
        r, streamed = self.request((STREAMS / "unknown.sse").read_text())
        self.assertEqual(r.content, [{"type": "hologram", "shape": "cube"}, {"type": "text", "text": "Hi."}])
        self.assertEqual((r.stop, streamed), ("end", ["Hi."]))

    def test_stop_reasons(self):
        for api, plain in (("end_turn", "end"), ("stop_sequence", "end"), ("tool_use", "tool_use"),
                           ("max_tokens", "max_tokens"), ("refusal", "refusal"), ("pause_turn", "pause"),
                           ("model_context_window_exceeded", "end")):
            self.assertEqual(self.request(message(BLOCKS, api))[0].stop, plain, api)

    def test_error_event_in_the_stream_raises(self):
        with self.assertRaises(providers.StatusError) as e:
            self.request((STREAMS / "error.sse").read_text(), message(BLOCKS))
        self.assertEqual((e.exception.status, e.exception.message), (529, "Overloaded"))
        self.assertEqual((len(self.opener.requests), self.sleeps), (1, []))  # half a sentence was shown

    def test_an_error_before_any_text_is_retried(self):
        r, streamed = self.request(error_event("api_error", "Upstream stream ended before terminal chunk"),
                                   message(BLOCKS))
        self.assertEqual((r.stop, streamed), ("tool_use", ["Reading it."]))
        self.assertEqual((len(self.opener.requests), len(self.sleeps)), (2, 1))

    def test_a_repeated_error_before_any_text_gives_up_after_the_retries(self):
        err = error_event("overloaded_error", "Overloaded")
        with self.assertRaises(providers.StatusError) as e:
            self.request(err, err, err, message(BLOCKS))
        self.assertEqual((e.exception.status, len(self.opener.requests)), (529, 3))

    def test_an_error_before_any_text_that_is_not_recoverable_is_not_retried(self):
        with self.assertRaises(providers.StatusError) as e:
            self.request(error_event("invalid_request_error", "bad request"), message(BLOCKS))
        self.assertEqual((e.exception.status, len(self.opener.requests)), (400, 1))

    def test_a_job_retries_an_error_after_text_because_nothing_was_read(self):
        p = self.provider((STREAMS / "error.sse").read_text(), message(BLOCKS))  # a job reads no text
        r = p.request("the prompt", [{"role": "user", "content": "hi"}], [{"name": "read"}], CFG,
                      lambda piece, thinking=False: None, retry_after_text=True)
        self.assertEqual((r.stop, len(self.opener.requests), len(self.sleeps)), ("tool_use", 2, 1))

    def test_a_stream_that_ends_early_is_not_a_finished_reply(self):
        raw = (STREAMS / "tool.sse").read_text()
        with self.assertRaises(providers.Unreachable) as e:  # cut after a text delta: no stop reason yet
            self.request(raw[:raw.index('event: content_block_stop\ndata: {"type":"content_block_stop","index":1}')])
        self.assertEqual(e.exception.message, "the stream broke off before the reply was complete")
        self.assertEqual(len(self.opener.requests), 1)
        # Cut after message_delta, before message_stop: the stop reason is in, and the SDK took it too.
        self.assertEqual(self.request(raw[:raw.index("event: message_stop")])[0].stop, "tool_use")

    def test_a_broken_stream_before_text_is_retried(self):
        r, streamed = self.request(Broken((STREAMS / "tool.sse").read_bytes()), message(BLOCKS))
        self.assertEqual((r.stop, streamed, len(self.sleeps)), ("tool_use", ["Reading it."], 1))

    def test_an_early_end_before_text_is_retried_too(self):
        raw = (STREAMS / "tool.sse").read_text()
        r, streamed = self.request(raw[:raw.index("event: content_block_start")], message(BLOCKS))
        self.assertEqual((r.stop, streamed, len(self.sleeps)), ("tool_use", ["Reading it."], 1))

    def test_a_broken_stream_after_text_is_not_retried(self):
        raw = (STREAMS / "error.sse").read_bytes()
        with self.assertRaises(providers.Unreachable):
            self.request(Broken(b"".join(line for line in raw.splitlines(keepends=True)
                                         if not line.startswith(b"event:"))), message(BLOCKS))
        self.assertEqual(len(self.opener.requests), 1)

    # Retries and errors

    def test_retried_statuses_then_success(self):
        for status in (408, 409, 429, 500, 529):
            r = self.request(http_error(status), message(BLOCKS))[0]
            self.assertEqual((r.stop, len(self.opener.requests)), ("tool_use", 2), status)

    def test_lost_connection_is_retried(self):
        r = self.request(urllib.error.URLError(ConnectionRefusedError("refused")), message(BLOCKS))[0]
        self.assertEqual((r.stop, len(self.opener.requests)), ("tool_use", 2))

    def test_no_retry_on_400_401_403(self):
        for status, kind in ((400, providers.StatusError), (401, providers.AuthError), (403, providers.StatusError)):
            with self.assertRaises(kind):
                self.request(http_error(status), message(BLOCKS))
            self.assertEqual(len(self.opener.requests), 1, status)
        self.assertEqual(self.sleeps, [])

    def test_the_server_decides_with_x_should_retry(self):
        r = self.request(http_error(400, headers=[("x-should-retry", "true")]), message(BLOCKS))[0]
        self.assertEqual(r.stop, "tool_use")
        with self.assertRaises(providers.StatusError):
            self.request(http_error(500, headers=[("x-should-retry", "false")]), message(BLOCKS))
        self.assertEqual(len(self.opener.requests), 1)

    def test_give_up_after_two_retries_with_backoff(self):
        with mock.patch("random.random", return_value=0.0):
            with self.assertRaises(providers.StatusError) as e:
                self.request(*[http_error(529, "Overloaded") for _ in range(4)])
        self.assertEqual((e.exception.status, e.exception.message), (529, "Overloaded"))
        self.assertEqual((len(self.opener.requests), self.sleeps), (3, [0.5, 1.0]))
        with mock.patch("random.random", return_value=1.0):  # the jitter takes off up to a quarter
            self.assertEqual([anthropic.pause(n, {}) for n in range(6)], [0.375, 0.75, 1.5, 3.0, 6.0, 6.0])

    def test_retry_after_headers(self):
        self.request(http_error(429, headers=[("retry-after", "3")]), message(BLOCKS))
        self.request(http_error(429, headers=[("retry-after-ms", "1500"), ("retry-after", "9")]), message(BLOCKS))
        self.assertEqual(self.sleeps, [3.0, 1.5])
        self.assertEqual(anthropic.pause(0, {"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}) <= 0.5, True)  # past

    def test_errors_become_mote_errors(self):
        for answers, kind, message_ in (([http_error(401, "invalid x-api-key")], providers.AuthError, "invalid x-api-key"),
                                        ([http_error(429, "slow down") for _ in range(3)], providers.RateLimited, "slow down"),
                                        ([http_error(500, "boom") for _ in range(3)], providers.StatusError, "boom"),
                                        ([urllib.error.URLError(OSError("no route"))] * 3, providers.Unreachable,
                                         "no route"),
                                        ([TimeoutError("timed out")] * 3, providers.Unreachable, "timed out")):
            with self.assertRaises(kind) as e:
                self.request(*answers)
            self.assertEqual(e.exception.message, message_)
            if kind is providers.StatusError:
                self.assertEqual(e.exception.status, 500)

    def test_missing_root_certificates_say_so(self):
        err = ssl.SSLCertVerificationError(1, "certificate verify failed: unable to get local issuer certificate")
        err.verify_code = 20
        with self.assertRaises(providers.Unreachable) as e:
            self.request(*[urllib.error.URLError(err)] * 3)
        self.assertIn("no root certificates", e.exception.message)

    # The fallback model

    def test_a_refusal_stands(self):
        r = self.request((STREAMS / "refusal_token.sse").read_text())[0]
        self.assertEqual((r.stop, len(self.opener.requests)), ("refusal", 1))

VERTEX = {**CFG, "provider": "vertex", "vertex_project": "proj-1", "vertex_region": "us-east5"}


USER = {"type": "authorized_user", "client_id": "cid", "client_secret": "csecret", "refresh_token": "rtok"}


class Redirects(unittest.TestCase):
    def test_a_redirect_is_an_error_and_the_key_stays_home(self):
        import http.server
        import threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.server.server_port, self.headers.get("x-api-key")))
                self.rfile.read(int(self.headers.get("content-length", 0)))
                self.send_response(302 if self.server is first else 404)
                self.send_header("location", f"http://127.0.0.1:{second.server_port}/elsewhere")
                self.send_header("content-length", "0")
                self.end_headers()
            do_GET = do_POST

            def log_message(self, *args):
                pass

        first, second = (http.server.HTTPServer(("127.0.0.1", 0), Handler) for _ in range(2))
        for server in (first, second):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        with mock.patch.dict(os.environ, {**ENV, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{first.server_port}"}):
            with self.assertRaises(providers.StatusError) as caught:
                Provider(CFG).request("sys", [{"role": "user", "content": "hi"}], [], CFG, lambda *t: None)
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(seen, [(first.server_port, "sk-test")])


class Google(Opener):
    """The Opener, which also plays Google's token endpoints: hands out tok1, tok2, ... or the given answers."""
    def __init__(self, *answers, tokens=()):
        super().__init__(*answers)
        self.tokens, self.auth = list(tokens), []

    def __call__(self, req, timeout):
        if req.full_url.endswith(":streamRawPredict"):
            return super().__call__(req, timeout)
        self.auth.append({"url": req.full_url, "headers": {k.lower(): v for k, v in req.header_items()},
                          "form": dict(urllib.parse.parse_qsl((req.data or b"").decode())), "timeout": timeout})
        a = self.tokens.pop(0) if self.tokens else {"access_token": f"tok{len(self.auth)}", "expires_in": 3599}
        if isinstance(a, BaseException):
            raise a
        return io.BytesIO(json.dumps(a).encode())


@mock.patch.dict(os.environ, {"ANTHROPIC_VERTEX_BASE_URL": "", **ENV})
class VertexProvider(unittest.TestCase):
    def setUp(self):  # a home of its own: never the gcloud files of this machine
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "GOOGLE_APPLICATION_CREDENTIALS": ""})
        env.start()
        self.addCleanup(env.stop)
        self.adc = self.home / ".config/gcloud/application_default_credentials.json"
        self.write(self.adc, USER)

    def write(self, path, creds):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(creds))

    def request(self, *answers, cfg=VERTEX, tokens=(), provider=None):
        self.opener = Google(*answers, tokens=tokens)
        p = provider or Provider(cfg, opener=self.opener, sleep=lambda s: None)
        return p.request("the prompt", [{"role": "user", "content": "hi"}], [], cfg, lambda *t: None), p

    def test_url_body_and_headers_for_a_region(self):
        r = self.request(message(BLOCKS))[0]
        req = self.opener.requests[0]
        self.assertEqual(req["url"], "https://us-east5-aiplatform.googleapis.com/v1/projects/proj-1/locations/us-east5"
                                     "/publishers/anthropic/models/claude-opus-5-5:streamRawPredict")
        self.assertNotIn("model", req["body"])
        self.assertEqual((req["body"]["anthropic_version"], req["body"]["stream"]), ("2026-10-21", True))
        self.assertEqual(req["headers"]["authorization"], "Bearer tok1")
        self.assertNotIn("anthropic-beta", req["headers"])
        self.assertNotIn("x-api-key", req["headers"])
        self.assertNotIn("anthropic-version", req["headers"])  # the SDK's Vertex client sent none
        self.assertEqual((r.content, len(self.opener.auth)), (BLOCKS, 1))

    def test_global_and_multi_region_hosts(self):
        for region, host in (("global", "aiplatform.googleapis.com"), ("eu", "aiplatform.eu.rep.googleapis.com"),
                             ("us", "aiplatform.us.rep.googleapis.com")):
            self.request(message(BLOCKS), cfg={**VERTEX, "vertex_region": region})
            self.assertEqual(self.opener.requests[0]["url"], f"https://{host}/v1/projects/proj-1/locations/{region}"
                                                             "/publishers/anthropic/models/claude-opus-5-5:streamRawPredict")

    def test_a_user_login_in_the_default_file_refreshes_its_token(self):
        self.request(message(BLOCKS))
        self.assertEqual(self.opener.auth, [{"url": "https://oauth2.googleapis.com/token", "headers": {}, "form": {
            "grant_type": "refresh_token", "client_id": "cid", "client_secret": "csecret", "refresh_token": "rtok"},
            "timeout": 30}])  # urllib adds the form content type on the way out

    def test_the_file_named_in_the_environment_comes_first(self):
        named = self.home / "elsewhere.json"
        self.write(named, {**USER, "refresh_token": "named"})
        with mock.patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": str(named)}):
            self.request(message(BLOCKS))
            self.assertEqual(self.opener.auth[0]["form"]["refresh_token"], "named")
            named.unlink()  # a named file that is gone is an error, not a reason to look elsewhere
            with self.assertRaises(providers.AuthError) as e:
                self.request(message(BLOCKS))
        self.assertEqual(e.exception.message, f"GOOGLE_APPLICATION_CREDENTIALS names {named}, which does not exist")
        self.assertEqual(self.opener.auth, [])

    def test_without_a_file_the_metadata_server_gives_the_token(self):
        self.adc.unlink()
        self.request(message(BLOCKS))
        self.assertEqual(self.opener.auth, [{"url": "http://metadata.google.internal/computeMetadata/v1/instance/"
                                                    "service-accounts/default/token",
                                             "headers": {"metadata-flavor": "Google"}, "form": {}, "timeout": 3}])
        self.assertEqual(self.opener.requests[0]["headers"]["authorization"], "Bearer tok1")
        with self.assertRaises(providers.AuthError) as e:  # not on a cloud machine either
            self.request(message(BLOCKS), tokens=[urllib.error.URLError("no such host")])
        self.assertEqual(e.exception.message, "no Google credentials: run `gcloud auth application-default login` "
                                              "or set GOOGLE_APPLICATION_CREDENTIALS (<urlopen error no such host>)")

    def test_token_is_kept_until_shortly_before_it_expires(self):
        self.opener = Google(*[message(BLOCKS)] * 4)
        p = Provider(VERTEX, opener=self.opener, sleep=lambda s: None)
        ask = lambda: p.request("the prompt", [{"role": "user", "content": "hi"}], [], VERTEX, lambda *t: None)
        for now in (1000, 1000 + 3500, 1000 + 3550, 1000 + 3550 + 3500):  # the token lives 3599 s
            with mock.patch("time.monotonic", return_value=now):
                ask()
        self.assertEqual([r["headers"]["authorization"] for r in self.opener.requests],
                         ["Bearer tok1", "Bearer tok1", "Bearer tok2", "Bearer tok2"])

    def test_a_401_fetches_a_new_token_once(self):
        self.request(http_error(401, "expired"), message(BLOCKS))
        self.assertEqual([r["headers"]["authorization"] for r in self.opener.requests], ["Bearer tok1", "Bearer tok2"])
        with self.assertRaises(providers.AuthError):
            self.request(http_error(401, "no"), http_error(401, "still no"), message(BLOCKS))
        self.assertEqual((len(self.opener.requests), len(self.opener.auth)), (2, 2))

    def test_other_credential_types_are_refused_by_name(self):
        self.write(self.adc, {"type": "external_account", "audience": "x"})
        with self.assertRaises(providers.AuthError) as e:
            self.request(message(BLOCKS))
        self.assertEqual(e.exception.message, f"Google credentials of type 'external_account' in {self.adc} are not "
                                              "supported: use a user login or a service account key")
        self.assertEqual((self.opener.auth, self.opener.requests), ([], []))

    def test_a_refused_or_broken_file_says_what_to_do_and_shows_no_secret(self):
        h = email.message.Message()
        refused = urllib.error.HTTPError("https://oauth2.googleapis.com/token", 400, "Bad Request", h, io.BytesIO(
            b'{"error": "invalid_grant", "error_description": "Token has been expired or revoked."}'))
        with self.assertRaises(providers.AuthError) as e:
            self.request(message(BLOCKS), tokens=[refused])
        self.assertEqual(e.exception.message, f"Google refused the credentials in {self.adc}: run `gcloud auth "
                                              "application-default login` again (HTTP Error 400: Bad Request)")
        self.adc.write_text("{not json")
        with self.assertRaises(providers.AuthError) as e:
            self.request(message(BLOCKS))
        self.assertTrue(e.exception.message.startswith(f"cannot read the Google credentials in {self.adc}: "))
        self.assertNotIn("not json", e.exception.message)
        for secret in ("csecret", "rtok"):
            self.assertNotIn(secret, e.exception.message)
        self.assertEqual(self.opener.requests, [])

if __name__ == "__main__":
    unittest.main()
