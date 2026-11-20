"""Shared setup for the Discussions tests: an app over a scratch database with a scripted chat model, and an SSE reader."""

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from pia.discuss import retrieve
from pia.discuss.retrieve import arxiv
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMUnavailable
from pia.server.app import create_app
from pia.store import db
from pia.worker import Services
from tests.platform_helpers import NOW, ScriptedChat, ScriptedLLM, add_item, add_source, make_db

BASE = "http://127.0.0.1"
FIXTURES = Path(__file__).parent / "fixtures" / "discussions"
ARTICLE = ("Hawking radiation is the thermal emission predicted for black holes. " * 30).strip()


def parse_sse(text: str) -> list[tuple[str, dict]]:
    """[(event, data)] from an event-stream body. Comments (keepalives) are skipped."""
    events = []
    for block in text.split("\n\n"):
        name, data = None, None
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if name:
            events.append((name, data))
    return events


def kinds(events) -> list[str]:
    return [name for name, _ in events]


class Duo:
    """What `GroqClient` is to the app: one object that streams chat (a ScriptedChat), answers strict-JSON calls (a ScriptedLLM: titles
    and summaries; the router, the citation check have scripts of their own) and searches the web (a ScriptedWeb). Without a script, a
    call fails as if the model were unreachable, so a test that does not care about titles, summaries or the web sees none of them."""

    def __init__(self, chat, json_llm, route_llm=None, verify_llm=None, web_llm=None, speech=None):
        self.chat, self.json_llm, self.route_llm, self.verify_llm, self.web_llm, self.speech = chat, json_llm, route_llm, verify_llm, web_llm, speech
        self._last = "chat"

    def _scripted(self):
        return {"route": self.route_llm, "verify": self.verify_llm, "web": self.web_llm, "json": self.json_llm}.get(self._last)

    @property
    def last_usage(self):
        scripted = self._scripted()
        return (scripted.last_usage if scripted else None) if self._last != "chat" else self.chat.last_usage

    @property
    def last_tool_calls(self):
        return getattr(self.web_llm, "last_tool_calls", None) if self._last == "web" else None

    def stream_chat(self, **kwargs):
        self._last = "chat"
        return self.chat.stream_chat(**kwargs)

    def complete_json(self, **kwargs):
        which = {"discussion_route": "route", "citation_check": "verify"}.get(kwargs.get("schema_name"), "json")
        self._last = which
        scripted = self._scripted()
        if scripted is None:
            raise LLMUnavailable(f"no {which} model in this test")
        return scripted.complete_json(**kwargs)

    def transcribe(self, **kwargs):
        self._last = "speech"
        if self.speech is None:
            raise LLMUnavailable("no speech model in this test")
        return self.speech.transcribe(**kwargs)

    def speak(self, **kwargs):
        self._last = "speech"
        if self.speech is None:
            raise LLMUnavailable("no speech model in this test")
        return self.speech.speak(**kwargs)

    def web_search(self, **kwargs):
        self._last = "web"
        if self.web_llm is None:
            raise LLMUnavailable("no web search in this test")
        return self.web_llm.web_search(**kwargs)

    @property
    def last_finish_reason(self):
        return self.chat.last_finish_reason


class ScriptedWeb:
    """A fake `GroqClient.web_search`: each call consumes one response (the last repeats): a list of {url, title} or an exception. Every
    request is kept in `calls`. `tools` is what a search 'ran' (its tool fee), reported even when the call then fails."""

    def __init__(self, *responses, usage=None, tools=None):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.usage = usage or {"input_tokens": 9000, "output_tokens": 300}
        self.tools = tools or {"search": 1, "open": 2}
        self.last_usage = None
        self.last_tool_calls = None

    def web_search(self, **kwargs):
        self.calls.append(kwargs)
        self.last_usage, self.last_tool_calls = dict(self.usage), dict(self.tools)
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731 - a resolver that says every site is public, so no test touches DNS


def quiet_sources() -> None:
    """Retrieval tests must neither wait out arXiv's 3 s throttle nor inherit a pause from an earlier test."""
    arxiv.THROTTLE = arxiv.Throttle(0.0, sleep=lambda seconds: None)
    retrieve.COOLDOWNS.clear()


def discussion_world(tmp_path, *scripts, key="gsk_test", config=None, json=None, route=None, web=None, environ=None, verify=None, search=None, speech=None):
    """A database with two items (one unread, one read), the app over it, and a ScriptedChat behind the metered client.
    `json` is a list of strict-JSON responses (dicts, callables or exceptions) for titles and summaries, in call order; `route`
    the same for the router (without it the router is unavailable, so replies are simply written), `verify` for the citation check (without
    it the check fails and citations are kept "not checked"). `web` is an httpx MockTransport handler for the sources' HTTP calls (and the
    pages a web search names); `search` a ScriptedWeb for the model's web search."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "platform.db"
    conn = make_db(path)
    source = add_source(conn, "AI Lab", domains=("ai",))
    unread = add_item(conn, "Black holes are not quite black", source=source, content=ARTICLE)
    read = add_item(conn, "A proof about prime numbers", source=source, content="We prove a theorem about primes.")
    conn.execute("UPDATE items SET read_at = ?, opened_at = ? WHERE id = ?", (db.iso(NOW), db.iso(NOW), read))
    conn.commit()
    chat = ScriptedChat(*scripts)
    json_llm = ScriptedLLM(*json) if json else None
    route_llm = ScriptedLLM(*route) if route else None
    verify_llm = ScriptedLLM(*verify) if verify else None
    duo = Duo(chat, json_llm, route_llm, verify_llm, search, speech)
    quiet_sources()
    handler = web or (lambda request: httpx.Response(404))  # `web` answers the sources' HTTP calls; by default every one is "not found"
    services = Services(http=httpx.Client(transport=httpx.MockTransport(handler)), config=config or ModelConfig(), groq_key=key)
    services.retriever = retrieve.Retriever(services.http, services.config, environ=environ or {}, root=tmp_path / "no-env-files", resolver=PUBLIC)
    services.new_meter = lambda: Meter(duo, services.config) if services.groq_key else None
    app = create_app(path, services, clock=lambda: NOW)
    return {"conn": conn, "unread": unread, "read": read, "chat": chat, "json": json_llm, "route": route_llm, "verify": verify_llm, "search": search, "speech": speech, "services": services, "app": app, "path": path,
            "client": TestClient(app, base_url=BASE)}


def say(world, discussion_id: int, text: str = "Why is that?", **extra):
    """POST a message and return (response, events)."""
    response = world["client"].post(f"/api/discussions/{discussion_id}/messages", json={"text": text, **extra})
    return response, parse_sse(response.text) if response.status_code == 200 else []


def start(world, item_key: str = "unread") -> int:
    response = world["client"].post(f"/api/items/{world[item_key]}/discussions", json={})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class Web:
    """An httpx handler that answers each host from a fixture and records every request."""

    def __init__(self, arxiv_file="arxiv_atom.xml", openalex_file="openalex_works.json", status=None):
        self.calls: list[str] = []
        self.files = {"export.arxiv.org": arxiv_file, "api.openalex.org": openalex_file}
        self.status = status or {}

    def __call__(self, request):
        host = request.url.host
        self.calls.append(host)
        if host in self.status:
            code, body = self.status[host]
            return httpx.Response(code, content=body)
        if host in self.files:
            return httpx.Response(200, content=fixture(self.files[host]))
        if host == "api.semanticscholar.org":
            return httpx.Response(200, content=fixture("semanticscholar_search.json"))
        return httpx.Response(404)
