"""Discussions milestone 10: hardening. The System page knows every Discussions job and shows today's search and speech use; the reply prompt
is version 3 (length discipline); and the model's reasoning text, which Groq streams beside the answer, never reaches a stored row or the page.

No network: the model is a GroqClient over an httpx.MockTransport.
"""

import json
import re
from datetime import timedelta
from pathlib import Path

import httpx

from pia.discuss.prompts import DISCUSS_SYSTEM, DISCUSS_VERSION, LENGTH_REMINDER
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import GroqClient
from pia.store import db
from tests.discuss_helpers import discussion_world, say, start
from tests.platform_helpers import NOW

STATIC = Path(__file__).resolve().parent.parent / "src" / "pia" / "server" / "static" / "js"
THOUGHT = "The user wants the eigenvalue story, so first recall the spectral theorem and then plan the answer."


def labels() -> dict[str, str]:
    """The friendly job names of the System page, read from the front end's own source."""
    text = (STATIC / "manage.js").read_text(encoding="utf-8")
    block = re.search(r"export const TASKS = \{(.*?)\};", text, re.S).group(1)
    return dict(re.findall(r'(\w+): "([^"]+)"', block))


def test_every_job_the_config_names_has_a_friendly_label_on_the_system_page():
    names = labels()
    wanted = set(ModelConfig.load().tasks) | {"discuss_title"}  # titles are metered under their own name though they use the routing model
    assert wanted <= set(names), sorted(wanted - set(names))
    assert all(len(label) > 6 and "_" not in label for label in names.values())
    for job in ("discuss", "discuss_route", "discuss_summary", "discuss_title", "discuss_verify", "discuss_learn", "discuss_record", "web_search", "transcribe", "speak"):
        assert job in names


def test_the_system_endpoint_reports_todays_web_searches_and_speech_spend(tmp_path):
    world = discussion_world(tmp_path, "x", config=ModelConfig.load())
    conn = world["conn"]
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, ok, cost_usd, unit, quantity) VALUES (?, 'groq', 'openai/gpt-oss-20b', 'web_search', 1, 0.01, 'requests', 3)", (db.iso(NOW - timedelta(days=2)),))
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, ok, cost_usd, unit, quantity) VALUES (?, 'groq', 'openai/gpt-oss-20b', 'web_search', 1, 0.01, 'requests', 3)", (db.iso(NOW),))
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, ok, cost_usd, unit, quantity) VALUES (?, 'groq', 'canopylabs/orpheus-v1-english', 'speak', 1, 0.12, 'characters', 5000)", (db.iso(NOW),))
    conn.commit()
    block = world["client"].get("/api/system").json()["discussions"]
    assert block == {"web_searches": 1, "web_cap": 10, "speech_usd": 0.12, "speech_cap_usd": 0.5}


def test_the_reply_prompt_is_version_3_and_states_the_length_rules():
    assert DISCUSS_VERSION == "discuss-v3"
    assert "200 words" in DISCUSS_SYSTEM and LENGTH_REMINDER.startswith("Length for this reply") and "Lead with the answer" in DISCUSS_SYSTEM and "menu of follow-up offers" in DISCUSS_SYSTEM
    assert len(DISCUSS_SYSTEM) / 3.6 < 1300  # the instructions stay a small share of the turn's budget


def streamed(chunks: list[dict]) -> bytes:
    return ("".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode()


def test_a_reply_streamed_with_reasoning_is_stored_and_sent_without_the_reasoning(tmp_path):
    chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
              {"choices": [{"index": 0, "delta": {"reasoning": THOUGHT[:50], "channel": "analysis"}}]},
              {"choices": [{"index": 0, "delta": {"reasoning": THOUGHT[50:], "channel": "analysis"}}]},
              {"choices": [{"index": 0, "delta": {"content": "An eigenvector keeps its direction."}}]},
              {"choices": [{"index": 0, "delta": {"content": " That is the whole idea."}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 400, "completion_tokens": 60, "total_tokens": 460}}]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx.Response(200, content=streamed(chunks), headers={"content-type": "text/event-stream"})
        return httpx.Response(429, json={"error": {"message": "busy"}}, headers={"retry-after": "60"})  # the router and the title are not needed here

    world = discussion_world(tmp_path, "unused", config=ModelConfig.load())
    client = GroqClient("gsk_test", httpx.Client(transport=httpx.MockTransport(handler)))
    world["services"].new_meter = lambda: Meter(client, world["services"].config)
    discussion = start(world)
    response, events = say(world, discussion, "what is an eigenvector?")
    assert events[-1][0] == "done" and events[-1][1]["message"]["content"] == "An eigenvector keeps its direction. That is the whole idea."
    conn = world["conn"]
    everything = response.text + json.dumps([dict(row) for table in ("discussion_messages", "llm_usage", "discussions") for row in conn.execute(f"SELECT * FROM {table}")])
    assert THOUGHT[:30] not in everything and "analysis" not in everything and '"reasoning"' not in everything
    assert conn.execute("SELECT prompt_version FROM discussion_messages WHERE role = 'assistant'").fetchone()[0] == "discuss-v3"


# ---------- accessibility regressions found by the M10 axe run ----------

CSS = (STATIC.parent / "app.css").read_text(encoding="utf-8")


def test_the_icon_rail_keeps_each_links_name_for_screen_readers():
    hidden = re.findall(r"([^{}]*)\{[^{}]*display:\s*none[^{}]*\}", CSS)
    assert not any(".rail .label" in selector for selector in hidden)  # display:none left the icon-only links unnamed (axe: link-name)


def test_the_toggle_switch_is_a_big_enough_target():
    rule = re.search(r"\.toggle input \{([^}]*)\}", CSS).group(1)
    assert int(re.search(r"height:\s*(\d+)px", rule).group(1)) >= 24 and int(re.search(r"width:\s*(\d+)px", rule).group(1)) >= 24  # axe: target-size


# ---------- found in the M10 retrieval check: an initial ended a "sentence", so a correct citation was judged against the claim "Edward V." and removed ----------

def test_the_citation_check_does_not_end_a_sentence_after_an_initial_or_an_abbreviation():
    from pia.discuss import verify
    text = "* Edward V. Frenkel, *Recent advances* (2004) is an overview of the Drinfeld and Lafforgue proof [3]. Dr. Hawking and Page et al. agree [1]. It ends here. Next."
    spans = [text[a:b] for a, b in verify._sentence_spans(text)]
    assert spans[0].startswith("* Edward V. Frenkel") and spans[0].endswith("proof [3].")
    assert spans[1] == "Dr. Hawking and Page et al. agree [1]." and spans[2:] == ["It ends here.", "Next."]


def test_a_request_to_find_research_is_a_retrieval_request_even_when_the_router_is_busy():
    from pia.discuss import route
    for text in ("Find research on the volatility smile and why Black-Scholes fails.", "What does the research say about minimum wages?", "point me to some studies on sim-to-real transfer", "any research on this?" ):
        assert route.RETRIEVE_WORDS.search(text), text
    for text in ("Explain this paper's argument", "why is that?", "I do research in my spare time and like it"):
        assert not route.RETRIEVE_WORDS.search(text), text


def test_full_width_citation_markers_are_validated_like_ordinary_ones():
    from pia.discuss import citations
    text, cited, removed = citations.validate("Card and Krueger found none\u30101\u3011. Another claim \u30109\u3011 and a pair \u30101, 2\u3011. Maths $x\in[0,1]$ stays.", {1, 2})
    assert text == "Card and Krueger found none[1]. Another claim and a pair [1, 2]. Maths $x\in[0,1]$ stays." and cited == [1, 2] and removed == 1


def test_the_summary_prompt_keeps_names_and_numbers_the_student_gave():
    from pia.discuss import prompts
    assert prompts.SUMMARY_VERSION == "discuss-summary-v2" and "Names and numbers the student gave" in prompts.SUMMARY_SYSTEM and "got wrong" in prompts.SUMMARY_SYSTEM
