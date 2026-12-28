"""
A small HTTP proxy that records what PyIceberg sends to a REST catalog, and that can inject answers.

A recorded exchange is sanitized before it is stored: it holds no Authorization, Cookie or Set-Cookie header, no body
of a token request or response, and no sensitive property. `write_trace` also refuses text that still holds a
credential that the test run knows.
"""

import http.client
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from iceberg_schema_evolution.models import is_refused_table_property

SENSITIVE_WORDS = {"password", "passwd", "secret", "token", "credential", "credentials", "apikey"}
SENSITIVE_PAIRS = {("api", "key"), ("access", "key"), ("private", "key")}
# The only request headers that a trace shows.
SHOWN_REQUEST_HEADERS = ("X-Iceberg-Access-Delegation", "Polaris-Realm")
# Exactly these fields may reach a file. A new field needs a rule here and a check in test_trace_safety.py.
TRACE_FIELDS = {"method", "path", "credential_sent", "headers", "request", "status", "response", "source"}
EXAMPLE_FIELDS = TRACE_FIELDS - {"source"}
HOP_BY_HOP = {"connection", "transfer-encoding", "content-length", "host", "keep-alive", "accept-encoding"}
OMITTED = "<omitted>"

# The path of Nessie's S3 signer holds a signed grant for one table.
_CREDENTIAL_URL = re.compile(
    r"://[^/\s\"']*@|[?&](X-Amz-(Signature|Credential|Security-Token)|sig|signature)=|/s3sign/", re.I
)
# A cautious guess: each JWT starts with this text (Base64 for `{"`). It finds a cut-off token too, but it also hides
# ordinary text such as `MickeyJones`. That is acceptable for these test files.
_JWT_START = "eyJ"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HASH = re.compile(r"\b[0-9a-f]{64}\b")  # a commit of Nessie
_LOOPBACK_PORT = re.compile(r"(127\.0\.0\.1|localhost):\d+")
_MILLIS = re.compile(r"\b1[6-9]\d{11}\b")
_ISO_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z?")


def is_sensitive_key(key: str) -> bool:
    """
    True for a key whose value must not be published.

    The words between '.', '-' and '_' count, as for a catalog property. Traces also need a rule for HTTP fields such
    as `clientSecret` and `pageToken`, so here the parts of a camelCase word count too. That extra rule is only for
    traces: do not copy it into a check of catalog properties.
    """
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", key)
    for text in (key, spaced):
        words = [word.lower() for word in re.split(r"[.\-_]", text)]
        if SENSITIVE_WORDS.intersection(words) or SENSITIVE_PAIRS.intersection(zip(words, words[1:], strict=False)):
            return True
    return False


def _is_hidden_key(key: str) -> bool:
    return is_sensitive_key(key) or is_refused_table_property(key)


def sanitize(value: Any) -> Any:
    """A copy of a JSON value without sensitive entries. Their number is shown, never their keys or values."""
    if isinstance(value, dict):
        kept = {k: sanitize(v) for k, v in value.items() if not _is_hidden_key(k)}
        if omitted := len(value) - len(kept):
            kept["<sensitive entries omitted>"] = omitted
        return kept
    if isinstance(value, list):
        # An item can be a property key, as in the removals of an update.
        return [OMITTED if isinstance(i, str) and _is_hidden_key(i) else sanitize(i) for i in value]
    if isinstance(value, str) and (_CREDENTIAL_URL.search(value) or _JWT_START in value):
        return OMITTED
    return value


def sanitize_path(path: str) -> str:
    parts = urlsplit(path)
    query = [(k, OMITTED if is_sensitive_key(k) else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    return parts.path + (f"?{urlencode(query, safe='<>')}" if query else "")


def _sanitize_body(body: bytes) -> Any:
    if not body:
        return None
    try:
        return sanitize(json.loads(body))
    except ValueError:
        return f"<{len(body)} bytes, not JSON>"


def is_token_path(path: str) -> bool:
    return urlsplit(path).path.endswith(("/oauth/tokens", "/token"))


def normalize(text: str) -> str:
    """Replace the values that differ on every run, so two recordings can be compared."""
    seen: dict[str, str] = {}
    text = _UUID.sub(lambda m: seen.setdefault(m.group(), f"<uuid-{len(seen) + 1}>"), text)
    text = _HASH.sub("<hash>", text)
    text = _ISO_TIME.sub("<time>", text)
    return _MILLIS.sub("0", _LOOPBACK_PORT.sub(r"\1:<port>", text))


def _sort_removals(exchange: dict) -> dict:
    """Sort the removals of a namespace update: PyIceberg takes them from a set. Everything else keeps its order."""
    request = exchange["request"]
    if not isinstance(request, dict) or not isinstance(request.get("removals"), list):
        return exchange
    return {**exchange, "request": {**request, "removals": sorted(request["removals"])}}


def example_of(exchange: dict) -> dict:
    """The part of an exchange that shows a behaviour: no table metadata, no server stack trace, no realm."""
    shown = {k: exchange[k] for k in EXAMPLE_FIELDS}
    shown["headers"] = {k: v for k, v in exchange["headers"].items() if k == "X-Iceberg-Access-Delegation"}
    for side in ("request", "response"):
        body = shown[side]
        if isinstance(body, dict) and ("metadata" in body or "schema" in body):
            shown[side] = "<table, not shown>"
        elif isinstance(body, dict) and isinstance(body.get("error"), dict):
            shown[side] = {"error": {k: v for k, v in body["error"].items() if k != "stack"}}
    return _sort_removals(shown)


def _check_fields(exchanges: list[dict], allowed: set[str]) -> None:
    for exchange in exchanges:
        if set(exchange) != allowed or not set(exchange["headers"]) <= set(SHOWN_REQUEST_HEADERS):
            raise AssertionError("an exchange holds a field or a header that a trace may not show")


def render_example(shows: str, server: str, exchanges: list[dict], secrets: set[str]) -> str:
    chosen = [example_of(e) for e in exchanges if "/v1/config" not in e["path"]]
    _check_fields(chosen, EXAMPLE_FIELDS)
    text = json.dumps({"shows": shows, "server": server, "exchanges": chosen}, indent=2, sort_keys=True) + "\n"
    assert_no_secret(text, secrets)
    return normalize(text)


def write_trace(path: Path, exchanges: list[dict], secrets: set[str]) -> None:
    """Write one sanitized exchange per line. Refuses to write if a known credential is still in the text."""
    _check_fields(exchanges, TRACE_FIELDS)
    shown: dict[str, Any] = {}
    lines = []
    for exchange in exchanges:
        # The discovery answer is long and the same for each catalog object: show it once.
        if "/v1/config" in exchange["path"]:
            if shown.setdefault(exchange["path"], exchange["response"]) is not exchange["response"]:
                if shown[exchange["path"]] == exchange["response"]:
                    exchange = {**exchange, "response": "<same as the first answer>"}
        lines.append(json.dumps(_sort_removals(exchange), sort_keys=True) + "\n")
    text = "".join(lines)
    assert_no_secret(text, secrets)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(normalize(text))


def assert_no_secret(text: str, secrets: set[str]) -> None:
    if any(secret in text for secret in secrets if secret) or _JWT_START in text or _CREDENTIAL_URL.search(text):
        raise AssertionError("a trace still holds a credential (the value is not shown)")


@dataclass
class Reply:
    """An injected answer. `close=True` drops the connection instead; `forward=True` does so after the server ran."""

    status: int = 200
    body: Any = None
    delay: float = 0
    close: bool = False
    forward: bool = False
    length: int | None = None  # the Content-Length of an answer to HEAD
    headers: dict[str, str] = field(default_factory=dict)


def error(status: int, kind: str = "InjectedException") -> Reply:
    return Reply(status, {"error": {"message": "injected", "type": kind, "code": status}})


@dataclass
class Rule:
    method: str
    path: re.Pattern
    reply: Reply | Callable[[str, bytes], Reply]
    times: int | None = None


@dataclass
class Recorder:
    """Use as a context manager. Without an upstream, a request that no rule answers gets 404."""

    upstream: str | None = None
    default_status: int = 404
    rules: list[Rule] = field(default_factory=list)
    # Changes a JSON answer of the upstream: (method, path, body) -> body
    rewrite: Callable[[str, str, Any], Any] | None = None
    exchanges: list[dict] = field(default_factory=list)
    # The raw Authorization header of each request, for a script that compares them. Never published.
    authorizations: list[str | None] = field(default_factory=list)

    def inject(self, method: str, path: str, reply, times: int | None = None) -> Rule:
        """Answer requests that match with `reply`. The newest rule wins."""
        rule = Rule(method, re.compile(path), reply, times)
        self.rules.insert(0, rule)
        return rule

    def __enter__(self) -> "Recorder":
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self._server.daemon_threads = True
        self.uri = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def calls(self, method: str = "", path: str = "") -> list[dict]:
        return [e for e in self.exchanges if method in ("", e["method"]) and re.search(path, e["path"])]

    def answer(self, method: str, path: str, headers, body: bytes) -> tuple[Reply, bytes, str]:
        for rule in self.rules:
            if rule.method in ("*", method) and rule.path.search(path) and rule.times != 0:
                if rule.times is not None:
                    rule.times -= 1
                reply = rule.reply(path, body) if callable(rule.reply) else rule.reply
                if reply.forward:
                    self._forward(method, path, headers, body)
                raw = b"" if reply.body is None else json.dumps(reply.body).encode()
                return reply, raw, "injected"
        if self.upstream is None:
            return Reply(self.default_status), b"", "injected"
        status, raw, length = self._forward(method, path, headers, body)
        if self.rewrite and raw:
            before = json.loads(raw)
            after = self.rewrite(method, path, json.loads(raw))
            if after != before:
                return Reply(status), json.dumps(after).encode(), "server, changed by the proxy"
        return Reply(status, length=length), raw, "server"

    def _forward(self, method: str, path: str, headers, body: bytes) -> tuple[int, bytes, int | None]:
        parts = urlsplit(self.upstream)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=60)
        try:
            kept = {k: v for k, v in headers.items() if k.lower() not in HOP_BY_HOP}
            connection.request(method, parts.path + path, body=body or None, headers=kept)
            response = connection.getresponse()
            length = response.getheader("Content-Length") if method == "HEAD" else None
            return response.status, response.read(), int(length) if length else None
        finally:
            connection.close()


def _handler_for(recorder: Recorder) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _handle(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            reply, raw, source = recorder.answer(self.command, self.path, self.headers, body)
            token_call = is_token_path(self.path)
            recorder.authorizations.append(self.headers["Authorization"])
            recorder.exchanges.append(
                {
                    "method": self.command,
                    "path": sanitize_path(self.path),
                    "credential_sent": "Authorization" in self.headers,
                    "headers": {h: self.headers[h] for h in SHOWN_REQUEST_HEADERS if h in self.headers},
                    "request": OMITTED if token_call else _sanitize_body(body),
                    "status": None if reply.close else reply.status,
                    "response": OMITTED if token_call else _sanitize_body(raw),
                    "source": source,
                }
            )
            time.sleep(reply.delay)
            if reply.close:
                self.close_connection = True
                return
            try:
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                if raw:
                    self.send_header("Content-Type", "application/json")
                if reply.status != 204:
                    self.send_header("Content-Length", str(len(raw) if reply.length is None else reply.length))
                self.end_headers()
                if self.command != "HEAD" and reply.status != 204:
                    self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = _handle

        def log_message(self, *_args) -> None:
            pass

    return Handler
