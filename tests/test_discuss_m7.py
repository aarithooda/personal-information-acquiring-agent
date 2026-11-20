"""M7: spoken replies on the server. The Groq speech request, the meter, the cap, /api/speech/speak, the fault switch and the settings (no network)."""

import json
from pathlib import Path

import httpx
import pytest

from pia.discuss import speech
from pia.intel.usage import BUDGET_EXCLUDED_TASKS, Meter, ModelConfig, speech_spent_today, spent_today
from pia.llm.client import GroqClient, LLMBadOutput, LLMRateLimited, LLMTermsRequired, LLMTimeout, LLMUnavailable
from pia.server.app import CSP
from pia.store import db
from tests.discuss_helpers import discussion_world, start
from tests.platform_helpers import NOW, ScriptedSpeech, make_db

FIXTURES = Path(__file__).parent / "fixtures" / "discussions"
ERRORS = json.loads((FIXTURES / "groq_errors.json").read_text(encoding="utf-8"))
WAV = b"RIFF....WAVEfake-audio"
SENTENCE = "Temperature is inversely proportional to mass, so a smaller black hole is hotter."


def make(handler):
    seen: list[httpx.Request] = []

    def recording(request):
        seen.append(request)
        return handler(request, len(seen))

    return GroqClient("gsk_TESTKEY", httpx.Client(transport=httpx.MockTransport(recording)), sleep=lambda seconds: None), seen


def config() -> ModelConfig:
    return ModelConfig.load()


# ---------- GroqClient.speak ----------

def test_the_request_is_a_wav_speech_request_with_the_chosen_voice_and_a_short_first_byte_allowance():
    client, seen = make(lambda request, n: httpx.Response(200, content=WAV, headers={"content-type": "audio/wav"}))
    audio = client.speak(model="canopylabs/orpheus-v1-english", voice="troy", text=SENTENCE)
    request = seen[0]
    assert audio == WAV
    assert request.method == "POST" and str(request.url) == "https://api.groq.com/openai/v1/audio/speech"
    assert request.headers["authorization"] == "Bearer gsk_TESTKEY"
    assert json.loads(request.content) == {"model": "canopylabs/orpheus-v1-english", "voice": "troy", "input": SENTENCE, "response_format": "wav"}
    assert request.extensions["timeout"]["read"] == 4.0
    client.speak(model="m", voice="troy", text="Hi.", first_byte_timeout=2.5)
    assert seen[1].extensions["timeout"]["read"] == 2.5


def test_terms_not_accepted_is_its_own_error_from_the_recorded_groq_answer():
    client, seen = make(lambda request, n: httpx.Response(400, json=ERRORS["speech_terms_required_400"]))
    with pytest.raises(LLMTermsRequired):
        client.speak(model="canopylabs/orpheus-v1-english", voice="hannah", text="Hello.")
    assert len(seen) == 1  # never retried: nothing the client does can fix it
    assert issubclass(LLMTermsRequired, LLMUnavailable)
    client, _ = make(lambda request, n: httpx.Response(400, json=ERRORS["bad_request_400"]))
    with pytest.raises(LLMUnavailable) as caught:  # any other 400 is an ordinary failure
        client.speak(model="m", voice="hannah", text="Hello.")
    assert not isinstance(caught.value, LLMTermsRequired)


def test_busy_slow_broken_and_empty_answers_are_classified_and_never_retried():
    client, seen = make(lambda request, n: httpx.Response(429, headers={"retry-after": "9"}, json=ERRORS["tpm_429"]))
    with pytest.raises(LLMRateLimited) as busy:
        client.speak(model="m", voice="hannah", text="Hello.")
    assert busy.value.retry_after == 9.0 and len(seen) == 1

    def slow(request, n):
        raise httpx.ReadTimeout("no first byte", request=request)

    client, seen = make(slow)
    with pytest.raises(LLMTimeout):
        client.speak(model="m", voice="hannah", text="Hello.")
    assert len(seen) == 1
    client, seen = make(lambda request, n: (_ for _ in ()).throw(httpx.ConnectError("down")))
    with pytest.raises(LLMUnavailable):
        client.speak(model="m", voice="hannah", text="Hello.")
    client, _ = make(lambda request, n: httpx.Response(503))
    with pytest.raises(LLMUnavailable):
        client.speak(model="m", voice="hannah", text="Hello.")
    client, _ = make(lambda request, n: httpx.Response(200, content=b""))
    with pytest.raises(LLMBadOutput):
        client.speak(model="m", voice="hannah", text="Hello.")


# ---------- the meter and the budgets ----------

def test_the_meter_bills_characters_at_the_configured_price():
    cfg = config()
    assert cfg.model_for("speak") == "canopylabs/orpheus-v1-english"
    assert cfg.prices["canopylabs/orpheus-v1-english"]["per_million_chars"] == 22.0
    assert cfg.discuss["speech_chunk_chars"] == 190 and cfg.discuss["speech_daily_usd"] == 0.5 and cfg.discuss["groq_voice"] is True
    meter = Meter(ScriptedSpeech(), cfg)
    meter.speak(model="canopylabs/orpheus-v1-english", voice="hannah", text=SENTENCE)
    record = meter.records[0]
    assert (record.task, record.unit, record.quantity, record.provider) == ("speak", "characters", float(len(SENTENCE)), "groq")
    assert record.cost_usd == pytest.approx(len(SENTENCE) / 1_000_000 * 22.0)
    assert cfg.speech_cost("canopylabs/orpheus-v1-english", 1_000_000) == pytest.approx(22.0)


def test_a_failed_request_is_recorded_with_no_quantity_and_no_cost_and_counts_for_nothing():
    conn = make_db()
    meter = Meter(ScriptedSpeech(), config(), clock=lambda: NOW)
    meter._llm.speak_responses = [LLMTermsRequired("terms")]
    with pytest.raises(LLMTermsRequired):
        meter.speak(model="canopylabs/orpheus-v1-english", voice="hannah", text="Hello.")
    meter.flush(conn)
    assert tuple(conn.execute("SELECT task, ok, quantity, cost_usd, unit FROM llm_usage").fetchone()) == ("speak", 0, 0.0, 0.0, "characters")
    assert speech_spent_today(conn, NOW) == 0.0


def test_spent_today_can_leave_speech_out_and_the_daily_budgets_do():
    conn = make_db()
    meter = Meter(ScriptedSpeech(), config(), clock=lambda: NOW)
    for _ in range(40):
        meter.speak(model="canopylabs/orpheus-v1-english", voice="hannah", text="x" * 190)
    meter.flush(conn)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 0.25)", (db.iso(NOW),))
    conn.commit()
    speech_cost = 40 * 190 / 1_000_000 * 22.0
    assert speech_spent_today(conn, NOW) == pytest.approx(speech_cost)
    assert spent_today(conn, NOW) == pytest.approx(0.25 + speech_cost)
    assert spent_today(conn, NOW, exclude_tasks=("speak",)) == pytest.approx(0.25)
    assert BUDGET_EXCLUDED_TASKS == ("speak",)


def test_speech_never_uses_up_the_models_daily_budget_in_the_worker_or_in_discussions(tmp_path):
    cfg = config()
    cfg.budget["daily_usd"] = 0.01
    world = discussion_world(tmp_path, "A reply.", config=cfg)
    conn = world["conn"]
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd, unit, quantity) VALUES (?, 'groq', 'canopylabs/orpheus-v1-english', 'speak', 0.40, 'characters', 18000)",
                 (db.iso(NOW),))
    conn.commit()
    discussion = start(world)
    response = world["client"].post(f"/api/discussions/{discussion}/messages", json={"text": "Why?"})
    assert "event: error" not in response.text and "event: done" in response.text  # a 40-cent speech bill does not trip the 1-cent text budget
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 0.02)", (db.iso(NOW),))
    conn.commit()
    blocked = world["client"].post(f"/api/discussions/{discussion}/messages", json={"text": "And then?"})
    assert "budget" in blocked.text  # real model spend still does


# ---------- POST /api/speech/speak ----------

def world_with(tmp_path, speech_fake=None, **options):
    speech_fake = speech_fake or ScriptedSpeech()
    options.setdefault("config", config())
    return discussion_world(tmp_path, "x", speech=speech_fake, **options), speech_fake


def say(world, text=SENTENCE, **extra):
    return world["client"].post("/api/speech/speak", json={"text": text, **extra})


def test_a_piece_is_spoken_as_wav_with_the_stored_voice_and_booked_in_characters(tmp_path):
    world, fake = world_with(tmp_path)
    response = say(world)
    assert response.status_code == 200 and response.headers["content-type"] == "audio/wav" and response.content == WAV
    call = fake.speak_calls[0]
    assert call["model"] == "canopylabs/orpheus-v1-english" and call["text"] == SENTENCE and call["voice"] == "hannah" and call["first_byte_timeout"] == 4.0
    row = world["conn"].execute("SELECT task, unit, quantity, cost_usd, ok FROM llm_usage WHERE task = 'speak'").fetchone()
    assert (row["unit"], row["quantity"], row["ok"]) == ("characters", float(len(SENTENCE)), 1) and row["cost_usd"] == pytest.approx(len(SENTENCE) * 22 / 1_000_000)
    world["client"].put("/api/discussions/settings", json={"voice": "daniel"})
    say(world)
    assert fake.speak_calls[1]["voice"] == "daniel"
    say(world, voice="austin")
    assert fake.speak_calls[2]["voice"] == "austin"  # a voice in the request wins (Settings' Preview)
    world["client"].put("/api/discussions/settings", json={"voice": "browser"})
    say(world)
    assert fake.speak_calls[3]["voice"] == "hannah"  # "Browser voice" in Settings never reaches Groq's voice list


def test_over_190_characters_is_refused_before_anything_is_sent(tmp_path):
    world, fake = world_with(tmp_path)
    assert say(world, "x" * 190).status_code == 200
    over = say(world, "x" * 191)
    assert over.status_code == 422 and over.json()["code"] == "speech_too_long" and "190" in over.json()["detail"]
    assert say(world, "x " * 100).status_code == 422  # whitespace is collapsed first: 199 characters
    assert say(world, "  " + "y" * 190 + "  ").status_code == 200  # but surrounding whitespace does not count
    assert len(fake.speak_calls) == 2
    assert say(world, "").status_code == 422 and say(world, "   ").status_code == 422 and say(world, "x" * 601).status_code == 422
    assert say(world, voice="nobody").status_code == 422 and say(world, voice="browser").status_code == 422
    assert world["client"].post("/api/speech/speak", json={"text": "Hi.", "surprise": 1}).status_code == 422
    assert len(fake.speak_calls) == 2


def test_the_daily_cap_is_a_429_with_a_code_and_nothing_is_called_once_it_is_reached(tmp_path):
    cfg = config()
    cfg.discuss["speech_daily_usd"] = 0.001
    world, fake = world_with(tmp_path, config=cfg)
    assert say(world, "x" * 40).status_code == 200  # 40 characters, about $0.0009: still under
    assert say(world, "x" * 40).status_code == 200  # the check is made before the request: this one runs and takes it over
    capped = say(world)
    assert capped.status_code == 429 and capped.json()["code"] == "speech_cap" and "browser" in capped.json()["detail"].lower()
    assert len(fake.speak_calls) == 2
    assert world["client"].get("/api/discussions/settings").json()["usage_today"]["speech_usd"] >= 0.001
    row = world["conn"].execute("SELECT COUNT(*) FROM llm_usage WHERE task = 'speak'").fetchone()[0]
    assert row == 2  # a refused piece books nothing


def test_the_cap_counts_only_today_and_only_speech(tmp_path):
    cfg = config()
    world, fake = world_with(tmp_path, config=cfg)
    conn = world["conn"]
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'brief', 5.0)", (db.iso(NOW),))
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd, unit) VALUES ('2026-11-01T10:00:00', 'groq', 'm', 'speak', 5.0, 'characters')")
    conn.commit()
    assert say(world).status_code == 200  # a big text bill and an old speech bill do not use up today's speech allowance
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd, unit) VALUES (?, 'groq', 'm', 'speak', 0.5, 'characters')", (db.iso(NOW),))
    conn.commit()
    assert say(world).status_code == 429


def test_no_key_is_503_and_a_failure_or_timeout_is_502_and_each_is_booked_as_failed(tmp_path):
    no_key = say(discussion_world(tmp_path / "a", "x", key=None))
    assert no_key.status_code == 503 and no_key.json()["code"] == "speech_no_key"
    world, fake = world_with(tmp_path / "b")
    fake.speak_responses = [LLMUnavailable("down"), LLMTimeout("slow"), LLMRateLimited("busy", retry_after=5), LLMBadOutput("empty")]
    for detail in ("PIA's voice is unavailable just now.", "took too long", "busy", "PIA's voice is unavailable just now."):
        failed = say(world)
        assert failed.status_code == 502 and failed.json()["code"] == "speech_failed" and detail in failed.json()["detail"] and "gsk_" not in failed.text
    rows = world["conn"].execute("SELECT ok, quantity, cost_usd FROM llm_usage WHERE task = 'speak'").fetchall()
    assert len(rows) == 4 and all(tuple(r) == (0, 0.0, 0.0) for r in rows)


def real_client_world(tmp_path, handler):
    """The app with the real GroqClient over a MockTransport, so the 503 mapping is tested from Groq's own recorded answer."""
    world, _ = world_with(tmp_path)
    services = world["services"]
    seen: list[httpx.Request] = []

    def recording(request):
        seen.append(request)
        return handler(request)

    services.new_meter = lambda: Meter(GroqClient("gsk_TESTKEY", httpx.Client(transport=httpx.MockTransport(recording)), sleep=lambda s: None), services.config)
    return world, seen


def test_groq_refusing_for_terms_becomes_503_speech_terms_required_and_costs_nothing(tmp_path):
    world, seen = real_client_world(tmp_path, lambda request: httpx.Response(400, json=ERRORS["speech_terms_required_400"]))
    response = say(world)
    assert response.status_code == 503 and response.json()["code"] == "speech_terms_required"
    assert "terms accepted in the Groq console" in response.json()["detail"] and "console.groq.com" not in response.text and "org_" not in response.text
    assert len(seen) == 1 and str(seen[0].url).endswith("/audio/speech")
    assert tuple(world["conn"].execute("SELECT ok, cost_usd FROM llm_usage WHERE task = 'speak'").fetchone()) == (0, 0.0)


def test_a_slow_groq_voice_is_502_and_a_good_one_is_billed_through_the_real_client(tmp_path):
    def slow(request):
        raise httpx.ReadTimeout("no first byte", request=request)

    world, _ = real_client_world(tmp_path / "a", slow)
    timed_out = say(world)
    assert timed_out.status_code == 502 and timed_out.json()["code"] == "speech_failed" and "too long" in timed_out.json()["detail"]
    world, seen = real_client_world(tmp_path / "b", lambda request: httpx.Response(200, content=WAV))
    assert say(world).content == WAV and json.loads(seen[0].content)["voice"] == "hannah"


def test_switched_off_means_503_speech_disabled_and_groq_is_never_contacted(tmp_path, monkeypatch):
    cfg = config()
    cfg.discuss["groq_voice"] = False
    world, fake = world_with(tmp_path / "a", config=cfg)
    off = say(world)
    assert off.status_code == 503 and off.json()["code"] == "speech_disabled" and fake.speak_calls == []
    assert world["client"].get("/api/bootstrap").json()["discussions"] == {"enabled": True, "speech": False}
    assert world["conn"].execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 0
    monkeypatch.setenv("PIA_GROQ_VOICE", "off")  # the environment switch does the same without touching the config
    world, fake = world_with(tmp_path / "b")
    assert say(world).json()["code"] == "speech_disabled" and fake.speak_calls == []
    monkeypatch.delenv("PIA_GROQ_VOICE")
    world, fake = world_with(tmp_path / "c")
    assert say(world).status_code == 200


def test_the_shipped_default_leaves_groq_voice_on():
    assert ModelConfig.load().discuss["groq_voice"] is True and speech.groq_voice_enabled(ModelConfig.load(), {}) is True
    assert speech.groq_voice_enabled(ModelConfig.load(), {"PIA_GROQ_VOICE": "off"}) is False


# ---------- the dev-only fault switch ----------

def test_the_fault_switch_is_inert_unless_set_to_a_known_value():
    assert speech.fault({}) is None and speech.fault({"PIA_SPEECH_FAULT": ""}) is None and speech.fault({"PIA_SPEECH_FAULT": "explode"}) is None
    assert [speech.fault({"PIA_SPEECH_FAULT": value}) for value in ("fail", "SLOW", " terms ")] == ["fail", "slow", "terms"]


def test_a_normal_run_ignores_the_switch_and_a_set_one_never_reaches_groq(tmp_path, monkeypatch):
    waited: list[float] = []
    monkeypatch.setattr(speech, "sleep", waited.append)
    world, fake = world_with(tmp_path / "a")
    assert say(world).status_code == 200 and len(fake.speak_calls) == 1 and waited == []
    monkeypatch.setenv("PIA_SPEECH_FAULT", "fail")
    failed = say(world)
    assert failed.status_code == 502 and failed.json()["code"] == "speech_failed" and len(fake.speak_calls) == 1
    monkeypatch.setenv("PIA_SPEECH_FAULT", "slow")
    slow = say(world)
    assert slow.status_code == 502 and "too long" in slow.json()["detail"] and waited == [4.5] and len(fake.speak_calls) == 1
    monkeypatch.setenv("PIA_SPEECH_FAULT", "terms")
    assert say(world).json()["code"] == "speech_terms_required" and len(fake.speak_calls) == 1
    assert world["conn"].execute("SELECT COUNT(*) FROM llm_usage WHERE task = 'speak'").fetchone()[0] == 1  # a simulated fault books nothing
    monkeypatch.delenv("PIA_SPEECH_FAULT")
    assert say(world).status_code == 200 and len(fake.speak_calls) == 2


def test_the_cap_and_the_off_switch_come_before_the_fault(tmp_path, monkeypatch):
    monkeypatch.setenv("PIA_SPEECH_FAULT", "fail")
    cfg = config()
    cfg.discuss["speech_daily_usd"] = 0.0
    world, _ = world_with(tmp_path / "a", config=cfg)
    assert say(world).json()["code"] == "speech_cap"
    cfg = config()
    cfg.discuss["groq_voice"] = False
    world, _ = world_with(tmp_path / "b", config=cfg)
    assert say(world).json()["code"] == "speech_disabled"


# ---------- CSP, settings, protection ----------

def test_the_csp_gains_media_src_and_nothing_else():
    assert "media-src 'self' blob:" in CSP
    without = CSP.replace(" media-src 'self' blob:;", "")
    assert without == ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self'; "
                       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


def test_the_csp_is_sent_on_pages_and_api_answers(tmp_path):
    world, _ = world_with(tmp_path)
    assert "media-src 'self' blob:" in world["client"].get("/api/bootstrap").headers["content-security-policy"]


def test_settings_report_the_voices_and_todays_speech_against_its_cap(tmp_path):
    world, fake = world_with(tmp_path)
    body = world["client"].get("/api/discussions/settings").json()
    assert body["voices"] == {"groq": ["autumn", "diana", "hannah", "austin", "daniel", "troy"], "verified": False, "browser": "browser"}
    assert body["usage_today"]["speech_usd"] == 0.0 and body["usage_today"]["speech_cap_usd"] == 0.5
    say(world, "x" * 100)
    assert world["client"].get("/api/discussions/settings").json()["usage_today"]["speech_usd"] == pytest.approx(100 * 22 / 1_000_000, abs=1e-5)
    assert world["client"].put("/api/discussions/settings", json={"voice": "browser"}).json()["voice"] == "browser"
    assert world["client"].put("/api/discussions/settings", json={"voice": "orpheus"}).status_code == 422
    world["conn"].execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('discussions_settings', ?)", (json.dumps({"voice": "ghost"}),))
    world["conn"].commit()
    assert world["client"].get("/api/discussions/settings").json()["voice"] == "hannah"


def test_a_discussion_says_whether_it_can_speak(tmp_path):
    world, _ = world_with(tmp_path / "a")
    discussion = start(world)
    assert world["client"].get(f"/api/discussions/{discussion}").json()["can_speak"] is True
    cfg = config()
    cfg.discuss["groq_voice"] = False
    world, _ = world_with(tmp_path / "b", config=cfg)
    assert world["client"].get(f"/api/discussions/{start(world)}").json()["can_speak"] is False


def test_the_endpoint_obeys_the_origin_check_and_the_password(tmp_path):
    from pia.server import auth

    world, fake = world_with(tmp_path)
    assert world["client"].post("/api/speech/speak", json={"text": "Hi."}, headers={"origin": "https://evil.example"}).status_code == 403
    auth.set_password(world["conn"], "correct horse battery")
    assert say(world).status_code == 401 and fake.speak_calls == []
    world["client"].post("/api/login", json={"password": "correct horse battery"})
    assert say(world).status_code == 200
