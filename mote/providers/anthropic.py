"""Claude through the Anthropic API or Vertex: HTTPS and server-sent events on the standard library, no SDK."""
import email.utils
import http.client
import json
import os
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from . import AuthError, RateLimited, Reply, StatusError, Unreachable

VERSION = "2026-10-21"  # the anthropic-version the SDK sent
RETRIES, TIMEOUT = 2, 600  # the SDK's defaults: two retries, ten minutes
TOKEN_URI = "https://oauth2.googleapis.com/token"
METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
HOSTS = {"global": "aiplatform.googleapis.com", "us": "aiplatform.us.rep.googleapis.com",
         "eu": "aiplatform.eu.rep.googleapis.com"}  # any other region: <region>-aiplatform.googleapis.com
# Anything else (end_turn, stop_sequence, ...) ends the turn.
STOP = {"tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal", "pause_turn": "pause"}
# An error event inside a stream names a type, not a status.
STATUS = {"invalid_request_error": 400, "authentication_error": 401, "permission_error": 403, "not_found_error": 404,
          "request_too_large": 413, "rate_limit_error": 429, "api_error": 500, "overloaded_error": 529}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # urllib would send the key again, to whatever host a 301 names
        return None  # the 3xx is then an ordinary status error


class Provider:
    name = "anthropic"  # Vertex too: same blocks, same signatures

    def __init__(self, cfg, opener=None, sleep=time.sleep):  # tests pass fakes
        self.open = opener or urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()), NoRedirect).open
        self.sleep = sleep
        self.vertex = cfg["provider"] == "vertex" and (cfg["vertex_project"], cfg["vertex_region"])
        self.token, self.token_until = None, 0.0

    def request(self, system, messages, tools, cfg, on_text, retry_after_text=False):
        body = {
            "model": cfg["model"],
            "max_tokens": cfg["max_tokens"],
            **({"system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]} if system else {}),  # a home with no tools and no soul has no prompt
            **({"tools": tools} if tools else {}),
            "messages": messages,
            "cache_control": {"type": "ephemeral"},  # moves the cache point to the end of the conversation
            "thinking": {"type": "adaptive", "display": "summarized"},  # a summary, for the state; without it the text is empty
            "output_config": {"effort": cfg["effort"]},
            "stream": True,
        }
        msg = self.stream(body, on_text, retry_after_text=retry_after_text)
        return Reply(msg["content"], STOP.get(msg["stop_reason"], "end"), plain(msg["usage"]))

    def post(self, body):
        """The URL, headers and bytes of one request."""
        headers = {"content-type": "application/json", "user-agent": "mote"}
        if self.vertex:  # the model moves into the URL and the version into the body
            project, region = self.vertex
            host = HOSTS.get(region, f"{region}-aiplatform.googleapis.com")
            base = os.environ.get("ANTHROPIC_VERTEX_BASE_URL") or f"https://{host}/v1"
            url = (f"{base.rstrip('/')}/projects/{project}/locations/{region}/publishers/anthropic/models/"
                   f"{urllib.parse.quote(body['model'], safe='@')}:streamRawPredict")
            body = {**{k: v for k, v in body.items() if k != "model"}, "anthropic_version": VERSION}
            return url, {**headers, "authorization": f"Bearer {self.access_token()}"}, json.dumps(body).encode()
        key, token = os.environ.get("ANTHROPIC_API_KEY"), os.environ.get("ANTHROPIC_AUTH_TOKEN")
        if not (key or token):
            raise AuthError("set ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN")
        headers.update({"anthropic-version": VERSION,
                        **({"x-api-key": key} if key else {"authorization": f"Bearer {token}"})})
        base = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        return base.rstrip("/") + "/v1/messages", headers, json.dumps(body).encode()

    def access_token(self):
        """A Vertex token, kept until a minute before it expires."""
        if not self.token or time.monotonic() > self.token_until:
            self.token = None
            self.token, life = self.google_token()
            self.token_until = time.monotonic() + life - 60
        return self.token

    def google_token(self):
        """A new token and its lifetime from Google's application default credentials, without gcloud: the file
        a person names or `gcloud auth application-default login` wrote, else the metadata server of a cloud VM."""
        named = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        path = named or os.path.join(os.environ["APPDATA"] if os.name == "nt" else os.path.expanduser("~/.config"),
                                     "gcloud", "application_default_credentials.json")
        try:
            with open(path) as f:
                creds = json.load(f)
        except FileNotFoundError:
            if named:
                raise AuthError(f"GOOGLE_APPLICATION_CREDENTIALS names {path}, which does not exist") from None
            creds = None
        except (OSError, ValueError) as e:
            raise AuthError(f"cannot read the Google credentials in {path}: {e}") from e
        if creds is None:
            req = urllib.request.Request(METADATA, headers={"Metadata-Flavor": "Google"})
            fix = ("no Google credentials: run `gcloud auth application-default login` "
                   "or set GOOGLE_APPLICATION_CREDENTIALS")
        elif creds.get("type") == "authorized_user":
            keys = ("client_id", "client_secret", "refresh_token")
            form = {"grant_type": "refresh_token", **{k: creds.get(k) for k in keys}}
            req = urllib.request.Request(TOKEN_URI, urllib.parse.urlencode(form).encode())
            fix = f"Google refused the credentials in {path}: run `gcloud auth application-default login` again"
        else:
            raise AuthError(f"Google credentials of type {creds.get('type')!r} in {path} are not supported: "
                            "use a user login or a service account key")
        try:
            with self.open(req, timeout=3 if creds is None else 30) as resp:
                got = json.load(resp)
            return got["access_token"], got["expires_in"]
        except (OSError, ValueError, KeyError) as e:  # the error names the status or the field, never a secret
            raise AuthError(f"{fix} ({e})") from e

    def stream(self, body, on_text, retries=RETRIES, retry_after_text=False):
        """One streamed request, joined into the final message (a plain dict)."""
        shown = False

        def show(piece, thinking=False):
            nonlocal shown
            shown = True
            on_text(piece, thinking)

        for attempt in range(retries + 1):
            try:
                resp = self.send(*self.post(body), retries)
            except AuthError:
                if not (self.vertex and self.token):
                    raise
                self.token = None  # revoked or expired early: one more try with a new token
                resp = self.send(*self.post(body), retries)
            with resp:
                try:
                    return accumulate(resp, show)
                except (OSError, http.client.HTTPException) as e:
                    if (shown and not retry_after_text) or attempt == retries:
                        raise Unreachable(f"the stream broke off: {e}") from e
                except (StatusError, RateLimited, Unreachable) as e:
                    # An error event inside the stream (a gateway's "upstream stream ended", an
                    # overloaded_error) is the failure a 5xx at connect time is, and takes the same
                    # retries: but only while nothing has been handed to the caller to read, unless
                    # the caller reads nothing at all (a job, whose text goes nowhere).
                    if (shown and not retry_after_text) or attempt == retries or not recoverable(e):
                        raise
            self.sleep(pause(attempt, {}))

    def send(self, url, headers, data, retries):
        """The open response. Like the SDK: two retries on 408, 409, 429, 5xx or a lost connection."""
        for attempt in range(retries + 1):
            try:
                return self.open(urllib.request.Request(url, data, headers), timeout=TIMEOUT)
            except urllib.error.HTTPError as e:
                err, hints = api_error(e), e.headers
                retry = {"true": True, "false": False}.get(  # the server can say
                    hints.get("x-should-retry"), e.code in (408, 409, 429) or e.code >= 500)
            except (OSError, http.client.HTTPException) as e:
                err, hints, retry = unreachable(e), {}, True
            if not retry or attempt == retries:
                raise err
            self.sleep(pause(attempt, hints))


def pause(attempt, hints):
    """Seconds before the next try: what the server asks for, else 0.5 s doubling up to 8 s, less up to a quarter."""
    for name, unit in (("retry-after-ms", 0.001), ("retry-after", 1)):
        try:
            after = float(hints.get(name)) * unit
            break
        except (TypeError, ValueError):
            pass
    else:
        date = email.utils.parsedate_tz(hints.get("retry-after") or "")
        after = date and email.utils.mktime_tz(date) - time.time()
    if after and after > 0:
        return min(after, 4294967.0)
    return min(0.5 * 2 ** attempt, 8.0) * (1 - 0.25 * random.random())


def failure(status, message):
    """The SDK's sorting: 401 is a sign-in failure, 429 a rate limit, anything else a plain status."""
    kind = {401: AuthError, 429: RateLimited}.get(status)
    return kind(message) if kind else StatusError(status, message)


def recoverable(e):
    """A mid-stream error worth another request: the same statuses send() retries."""
    return isinstance(e, (RateLimited, Unreachable)) or e.status in (408, 409, 429) or e.status >= 500


def api_error(e):
    with e:  # frees the connection
        raw = e.read().decode(errors="replace")
    try:
        return failure(e.code, json.loads(raw)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return failure(e.code, raw.strip() or f"HTTP {e.code} {e.reason}")


def unreachable(e):
    reason = getattr(e, "reason", e)
    if getattr(reason, "verify_code", None) == 20:  # unable to get local issuer certificate
        return Unreachable("TLS: this Python has no root certificates. On a python.org build for macOS, "
                           "run \"Install Certificates.command\" in its folder under /Applications.")
    return Unreachable(str(reason) or type(reason).__name__)


def events(lines):
    """The data of each server-sent event. An error event's data has the type "error" too."""
    data = []
    for raw in lines:
        line = raw.decode().rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[6:] if line.startswith("data: ") else line[5:])
        elif not line and data:
            yield "\n".join(data)
            data = []
    if data:
        yield "\n".join(data)


def accumulate(lines, on_text):
    """The final message, joined as the SDK joined it. Blocks and deltas of unknown types pass through as sent."""
    msg, tool_json = None, {}
    for data in events(lines):
        e = json.loads(data)
        kind = e.get("type")
        if kind == "error":
            err = e.get("error") or {}
            raise failure(STATUS.get(err.get("type"), 500), err.get("message") or data)
        if kind == "message_start":
            msg = e["message"]
        elif kind == "content_block_start":
            msg["content"].append(e["content_block"])
        elif kind == "content_block_delta":
            i, d = e["index"], e["delta"]
            b, pair = msg["content"][i], (d.get("type"), msg["content"][i].get("type"))
            if pair == ("text_delta", "text"):
                b["text"] += d["text"]
                on_text(d["text"])
            elif pair == ("thinking_delta", "thinking"):
                b["thinking"] += d["thinking"]
                on_text(d["thinking"], True)
            elif pair == ("signature_delta", "thinking"):
                b["signature"] = d["signature"]
            elif pair[0] == "input_json_delta":
                tool_json[i] = tool_json.get(i, "") + d["partial_json"]
            elif pair == ("citations_delta", "text"):
                b["citations"] = (b.get("citations") or []) + [d["citation"]]
        elif kind == "message_delta":
            msg.update({k: e["delta"].get(k) for k in ("stop_reason", "stop_sequence", "stop_details")})
            msg["usage"].update({k: v for k, v in (e.get("usage") or {}).items() if v is not None})
    if msg is None or msg.get("stop_reason") is None:  # the SDK took a cut-off reply for a finished one
        raise Unreachable("the stream broke off before the reply was complete")
    for i, raw in tool_json.items():
        try:
            msg["content"][i]["input"] = json.loads(raw)
        except ValueError:
            pass  # cut off mid-call; the loop never runs it
    msg["content"] = [{k: v for k, v in b.items() if v is not None} for b in msg["content"]]
    return msg


def plain(u):
    return {"in": u.get("input_tokens") or 0, "out": u.get("output_tokens") or 0,
            "read": u.get("cache_read_input_tokens") or 0, "write": u.get("cache_creation_input_tokens") or 0}
