"""Golden test: the exact request PIA sends Groq, for one `assess` call and one `brief` call.

The provider-neutral model layer must not change what the owner's Groq setup sends. This pins the URL, the
headers (key redacted) and the JSON body that the real pipeline functions (`assess_pending`, `write_brief`) produce,
against a recording `httpx.MockTransport`. The expected values live in tests/fixtures/golden_groq_requests.json,
captured from the code before the provider work started. To regenerate them deliberately, run once with
PIA_UPDATE_GOLDEN=1 and review the diff.
"""

import json
import os
from pathlib import Path

import httpx

from pia.intel.assess import assess_pending
from pia.intel.brief import write_brief
from pia.llm.client import GroqClient
from tests.platform_helpers import NOW, add_item, add_source, make_db

GOLDEN = Path(__file__).parent / "fixtures" / "golden_groq_requests.json"
KEY = "gsk_GOLDENKEY"


def _reply(request: httpx.Request) -> httpx.Response:
    schema_name = json.loads(request.content)["response_format"]["json_schema"]["name"]
    if schema_name == "item_brief":
        content = {"summary": "S.", "why_it_matters": "W.", "key_points": ["K."], "sections": []}
    else:
        body = json.loads(request.content)
        count = json.loads(body["messages"][1]["content"].split("<items>\n")[1].split("\n</items>")[0]).__len__()
        content = {"results": [{"index": i, "domain": "ai", "kind": "article", "significance": 3, "summary": "S.", "topics": [], "entities": []}
                               for i in range(count)]}
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 10, "completion_tokens": 5}})


def capture() -> dict:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply(request)

    client = GroqClient(KEY, httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    conn = make_db()
    add_source(conn, "Feed")
    paper = add_item(conn, "A paper on language models", content="We study large language model agents in depth. " * 12, kind="paper")
    add_item(conn, "Another post about neural networks", content="Machine learning notes. " * 10)
    assess_pending(conn, client, "openai/gpt-oss-20b", NOW)
    write_brief(conn, client, "openai/gpt-oss-120b", paper, NOW)
    captured = {}
    for label, request in zip(("assess", "brief"), seen):
        headers = {k: ("Bearer <redacted>" if k == "authorization" and KEY in v else v) for k, v in request.headers.items() if k in ("authorization", "content-type")}
        captured[label] = {"method": request.method, "url": str(request.url), "headers": headers, "body": json.loads(request.content)}
    assert len(seen) == 2
    return captured


def test_groq_requests_are_byte_for_byte_what_they_were_before_the_provider_work():
    captured = capture()
    if os.environ.get("PIA_UPDATE_GOLDEN"):
        GOLDEN.write_text(json.dumps(captured, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert captured == expected
    assert KEY not in json.dumps(expected)
