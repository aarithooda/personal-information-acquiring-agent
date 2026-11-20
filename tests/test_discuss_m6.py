"""M6: voice input on the server. The Groq transcription request, the meter, /api/speech/transcribe and the settings (no network)."""

import builtins
import json
import tempfile
from pathlib import Path

import httpx
import pytest

from pia.discuss import voice
from pia.intel.usage import Meter, ModelConfig, transcribed_today
from pia.llm.client import GroqClient, LLMBadOutput, LLMRateLimited, LLMTooLarge, LLMUnavailable, audio_filename
from pia.server.discuss_api import AUDIO_MAX_BYTES
from tests.discuss_helpers import discussion_world, start
from tests.platform_helpers import NOW, ScriptedSpeech

FIXTURES = Path(__file__).parent / "fixtures" / "discussions"
WHISPER = (FIXTURES / "groq_whisper_verbose.json").read_text(encoding="utf-8")
AUDIO = b"\x1aE\xdf\xa3" + b"opus-bytes" * 50  # not real audio: the fakes never decode it


def make(handler):
    seen: list[httpx.Request] = []
    sleeps: list[float] = []

    def recording(request):
        seen.append(request)
        return handler(request, len(seen))

    return GroqClient("gsk_TESTKEY", httpx.Client(transport=httpx.MockTransport(recording)), sleep=sleeps.append), seen, sleeps


def ok(request, n):
    return httpx.Response(200, content=WHISPER.encode(), headers={"content-type": "application/json"})


def fields(request: httpx.Request) -> dict:
    """The text fields of a multipart body, by name; the file part is returned as (filename, content type, bytes)."""
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    found = {}
    for part in request.content.split(b"--" + boundary):
        if b'name="' not in part:
            continue
        head, _, body = part.partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        body = body.rsplit(b"\r\n", 1)[0]
        if b'filename="' in head:
            filename = head.split(b'filename="')[1].split(b'"')[0].decode()
            content_type = head.split(b"Content-Type: ")[1].split(b"\r\n")[0].decode()
            found[name] = (filename, content_type, body)
        else:
            found[name] = body.decode()
    return found


# ---------- GroqClient.transcribe ----------

def test_request_shape_is_multipart_verbose_json_english_with_the_vocabulary_prompt():
    client, seen, _ = make(ok)
    result = client.transcribe(model="whisper-large-v3-turbo", audio=AUDIO, content_type="audio/webm;codecs=opus", prompt="A spoken question about: Hawking radiation.")
    request = seen[0]
    assert request.method == "POST" and str(request.url) == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert request.headers["authorization"] == "Bearer gsk_TESTKEY"
    sent = fields(request)
    assert sent["model"] == "whisper-large-v3-turbo" and sent["response_format"] == "verbose_json" and sent["language"] == "en"
    assert sent["prompt"] == "A spoken question about: Hawking radiation."
    assert sent["file"] == ("clip.webm", "audio/webm", AUDIO)
    assert result["seconds"] == pytest.approx(9.755, abs=0.001) and result["text"].startswith("The largest eigenvalue")


def test_no_prompt_field_is_sent_when_there_is_no_prompt():
    client, seen, _ = make(ok)
    client.transcribe(model="m", audio=AUDIO, content_type="audio/wav")
    assert "prompt" not in fields(seen[0]) and fields(seen[0])["file"][0] == "clip.wav"


@pytest.mark.parametrize("mime, name", [("audio/webm;codecs=opus", "clip.webm"), ("audio/ogg; codecs=opus", "clip.ogg"), ("audio/mp4", "clip.mp4"),
                                         ("audio/mpeg", "clip.mp3"), ("audio/x-wav", "clip.wav"), ("audio/unknown", "clip.webm")])
def test_the_file_name_follows_the_mime_type(mime, name):
    assert audio_filename(mime) == name


def test_a_busy_free_tier_is_reported_with_the_wait_and_not_waited_out():
    client, seen, sleeps = make(lambda request, n: httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"message": "Rate limit reached. Please try again in 7s."}}))
    with pytest.raises(LLMRateLimited) as caught:
        client.transcribe(model="m", audio=AUDIO, content_type="audio/webm")
    assert caught.value.retry_after == 7.0 and len(seen) == 1 and sleeps == []


def test_other_failures_are_classified_and_a_server_error_is_retried_once():
    client, seen, sleeps = make(lambda request, n: httpx.Response(503) if n == 1 else httpx.Response(200, content=WHISPER.encode()))
    assert client.transcribe(model="m", audio=AUDIO, content_type="audio/webm")["text"]
    assert len(seen) == 2 and sleeps == [1.0]
    for status, error in ((413, LLMTooLarge), (400, LLMBadOutput), (401, LLMUnavailable)):
        client, seen, _ = make(lambda request, n, status=status: httpx.Response(status, json={"error": {"message": "x"}}))
        with pytest.raises(error):
            client.transcribe(model="m", audio=AUDIO, content_type="audio/webm")
        assert len(seen) == 1
    client, seen, _ = make(lambda request, n: (_ for _ in ()).throw(httpx.ConnectError("down")))
    with pytest.raises(LLMUnavailable):
        client.transcribe(model="m", audio=AUDIO, content_type="audio/webm")
    assert len(seen) == 2


def test_an_answer_without_text_is_bad_output_and_silence_becomes_empty_text():
    client, _, _ = make(lambda request, n: httpx.Response(200, json={"nope": 1}))
    with pytest.raises(LLMBadOutput):
        client.transcribe(model="m", audio=AUDIO, content_type="audio/webm")
    silent = {"text": " Thank you.", "duration": 3.0, "segments": [{"no_speech_prob": 0.97}]}
    client, _, _ = make(lambda request, n: httpx.Response(200, json=silent))
    assert client.transcribe(model="m", audio=AUDIO, content_type="audio/webm") == {"text": "", "seconds": 3.0}


# ---------- the cost meter ----------

def test_the_meter_bills_audio_seconds_with_a_ten_second_minimum_at_the_configured_hourly_price():
    config = ModelConfig.load()
    assert config.model_for("transcribe") == "whisper-large-v3-turbo" and config.prices["whisper-large-v3-turbo"]["per_hour"] == 0.04
    speech = ScriptedSpeech({"text": "hi", "seconds": 2.0}, {"text": "long", "seconds": 90.0})
    meter = Meter(speech, config)
    meter.transcribe(model="whisper-large-v3-turbo", audio=AUDIO, content_type="audio/webm")
    meter.transcribe(model="whisper-large-v3-turbo", audio=AUDIO, content_type="audio/webm")
    short, long = meter.records
    assert (short.task, short.unit, short.quantity) == ("transcribe", "seconds", 10.0) and short.cost_usd == pytest.approx(10 / 3600 * 0.04)
    assert long.quantity == 90.0 and long.cost_usd == pytest.approx(0.001) and short.provider == "groq"


def test_a_failed_transcription_is_recorded_with_no_quantity_and_no_cost(tmp_path):
    from tests.platform_helpers import make_db

    conn = make_db()
    meter = Meter(ScriptedSpeech(LLMUnavailable("down")), ModelConfig.load(), clock=lambda: NOW)
    with pytest.raises(LLMUnavailable):
        meter.transcribe(model="whisper-large-v3-turbo", audio=AUDIO, content_type="audio/webm")
    meter.flush(conn)
    row = conn.execute("SELECT task, ok, quantity, cost_usd, unit FROM llm_usage").fetchone()
    assert tuple(row) == ("transcribe", 0, 0.0, 0.0, "seconds")
    assert transcribed_today(conn, NOW) == {"requests": 0, "seconds": 0.0, "usd": 0.0}


# ---------- POST /api/speech/transcribe ----------

def post(world, data=AUDIO, content_type="audio/webm;codecs=opus", **params):
    return world["client"].post("/api/speech/transcribe", content=data, headers={"content-type": content_type}, params=params)


def test_the_raw_body_is_transcribed_with_a_prompt_from_the_discussion_and_costed(tmp_path):
    speech = ScriptedSpeech({"text": "Why does the temperature go up?", "seconds": 4.2})
    world = discussion_world(tmp_path, "x", speech=speech, config=ModelConfig.load())
    discussion = start(world)
    response = post(world, discussion=discussion)
    assert response.status_code == 200 and response.json() == {"text": "Why does the temperature go up?", "seconds": 4.2}
    call = speech.calls[0]
    assert call["audio"] == AUDIO and call["content_type"] == "audio/webm;codecs=opus" and call["language"] == "en" and call["model"] == "whisper-large-v3-turbo"
    assert "Black holes are not quite black" in call["prompt"]
    row = world["conn"].execute("SELECT task, unit, quantity, cost_usd, ok FROM llm_usage WHERE task = 'transcribe'").fetchone()
    assert (row["unit"], row["quantity"], row["ok"]) == ("seconds", 10.0, 1) and row["cost_usd"] == pytest.approx(10 / 3600 * 0.04)


def test_without_a_discussion_the_prompt_is_empty_and_the_audio_type_is_required(tmp_path):
    speech = ScriptedSpeech()
    world = discussion_world(tmp_path, "x", speech=speech)
    assert post(world).status_code == 200 and speech.calls[0]["prompt"] == ""
    assert post(world, content_type="application/json").status_code == 415
    assert post(world, data=b"").status_code == 422
    assert len(speech.calls) == 1


def test_a_recording_over_ten_megabytes_is_refused_before_anything_is_sent(tmp_path):
    speech = ScriptedSpeech()
    world = discussion_world(tmp_path, "x", speech=speech)
    response = post(world, data=b"\0" * (AUDIO_MAX_BYTES + 1))
    assert response.status_code == 413 and speech.calls == []
    assert post(world, data=b"\0" * AUDIO_MAX_BYTES).status_code == 200  # exactly the limit is accepted


def test_the_audio_is_never_written_to_disk(tmp_path, monkeypatch):
    speech = ScriptedSpeech()
    world = discussion_world(tmp_path, "x", speech=speech)
    writes: list[tuple] = []
    real_open = builtins.open

    def watching_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            writes.append((str(file), mode))
        return real_open(file, mode, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("a temporary file was created for the audio")

    monkeypatch.setattr(builtins, "open", watching_open)
    for name in ("NamedTemporaryFile", "SpooledTemporaryFile", "TemporaryFile", "mkstemp", "mkdtemp"):
        monkeypatch.setattr(tempfile, name, forbidden)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    assert post(world, data=b"\1\2\3" * 200_000).status_code == 200
    assert writes == [] and sorted(p.name for p in tmp_path.rglob("*")) == before


def test_no_key_is_503_and_a_groq_failure_is_502_and_a_busy_free_tier_is_a_clear_429(tmp_path):
    assert post(discussion_world(tmp_path / "a", "x", key=None)).status_code == 503
    world = discussion_world(tmp_path / "b", "x", speech=ScriptedSpeech(LLMUnavailable("down")))
    failed = post(world)
    assert failed.status_code == 502 and "gsk_" not in failed.text
    assert world["conn"].execute("SELECT ok, quantity FROM llm_usage WHERE task = 'transcribe'").fetchone()[:] == (0, 0.0)
    busy = post(discussion_world(tmp_path / "c", "x", speech=ScriptedSpeech(LLMRateLimited("busy", retry_after=12.4))))
    assert busy.status_code == 429 and busy.json()["code"] == "rate_limited" and "13 seconds" in busy.json()["detail"] and busy.headers["retry-after"] == "13"
    assert post(discussion_world(tmp_path / "d", "x", speech=ScriptedSpeech(LLMBadOutput("x")))).status_code == 502
    assert post(discussion_world(tmp_path / "e", "x", speech=ScriptedSpeech(LLMTooLarge("x")))).status_code == 413


def test_the_endpoint_obeys_the_origin_check(tmp_path):
    world = discussion_world(tmp_path, "x", speech=ScriptedSpeech())
    response = world["client"].post("/api/speech/transcribe", content=AUDIO, headers={"content-type": "audio/webm", "origin": "https://evil.example"})
    assert response.status_code == 403


# ---------- the vocabulary prompt ----------

def test_the_prompt_holds_the_title_topics_and_recent_concepts_within_the_limit(tmp_path):
    world = discussion_world(tmp_path, "x")
    conn = world["conn"]
    discussion = start(world)
    for index, name in enumerate(["Eigenvalue", "Schwarzschild radius", "Hilbert space", "Hidden one", "eigenvalue"]):
        if conn.execute("SELECT 1 FROM concepts WHERE lower(name) = ?", (name.lower(),)).fetchone():
            continue
        cid = conn.execute("INSERT INTO concepts (slug, name, hidden, created_at) VALUES (?, ?, ?, ?)", (f"c{index}", name, int(name == "Hidden one"), "2026-11-15T00:00:00")).lastrowid
        conn.execute("INSERT INTO concept_events (concept_id, kind, created_at) VALUES (?, 'encountered', ?)", (cid, f"2026-11-15T0{index}:00:00"))
    conn.commit()
    prompt = voice.vocabulary_prompt(conn, discussion)
    assert prompt.startswith("A spoken question about: Black holes are not quite black.")
    assert "Schwarzschild radius" in prompt and "Hilbert space" in prompt and "Eigenvalue" in prompt and "Hidden one" not in prompt
    assert prompt.index("Hilbert space") < prompt.index("Eigenvalue")  # most recently met first
    assert voice.vocabulary_prompt(conn, None) == "" and voice.vocabulary_prompt(conn, 9999) == ""


def test_a_long_vocabulary_is_cut_at_a_whole_term_and_stays_under_224_tokens(tmp_path):
    world = discussion_world(tmp_path, "x")
    conn = world["conn"]
    discussion = start(world)
    for index in range(40):
        cid = conn.execute("INSERT INTO concepts (slug, name, created_at) VALUES (?, ?, ?)", (f"k{index}", f"Quasi-stationary distribution number {index}", "2026-11-15T00:00:00")).lastrowid
        conn.execute("INSERT INTO concept_events (concept_id, kind, created_at) VALUES (?, 'encountered', ?)", (cid, "2026-11-15T00:00:00"))
    conn.commit()
    prompt = voice.vocabulary_prompt(conn, discussion)
    assert len(prompt) <= voice.PROMPT_MAX_CHARS and prompt.endswith(".") and not prompt.endswith("number.")
    assert len(prompt) / 2.5 <= 224  # even at a pessimistic 2.5 characters a token


# ---------- GET/PUT /api/discussions/settings ----------

def test_the_default_is_review_before_send_and_usage_today_reports_what_exists(tmp_path):
    world = discussion_world(tmp_path, "x", speech=ScriptedSpeech({"text": "hello", "seconds": 30.0}))
    got = world["client"].get("/api/discussions/settings")
    assert got.status_code == 200
    body = got.json()
    assert body["auto_send_transcripts"] is False and body["speak_default"] is False and body["voice"] == "hannah"
    assert body["usage_today"] == {"web_searches": 0, "web_cap": 10, "transcribe_seconds": 0.0, "transcribe_usd": 0.0, "speech_usd": 0.0, "speech_cap_usd": 0.5}
    post(world)
    assert world["client"].get("/api/discussions/settings").json()["usage_today"]["transcribe_seconds"] == 30.0


def test_the_settings_can_be_changed_one_at_a_time_and_are_validated(tmp_path):
    world = discussion_world(tmp_path, "x")
    client = world["client"]
    changed = client.put("/api/discussions/settings", json={"auto_send_transcripts": True})
    assert changed.status_code == 200 and changed.json()["auto_send_transcripts"] is True and changed.json()["voice"] == "hannah"
    assert client.get("/api/discussions/settings").json()["auto_send_transcripts"] is True
    assert client.put("/api/discussions/settings", json={"voice": "daniel", "speak_default": True}).json()["voice"] == "daniel"
    assert client.get("/api/discussions/settings").json()["auto_send_transcripts"] is True  # untouched by the second change
    assert client.put("/api/discussions/settings", json={"auto_send_transcripts": "yes please"}).status_code == 422
    assert client.put("/api/discussions/settings", json={"surprise": 1}).status_code == 422
    assert client.put("/api/discussions/settings", json={"voice": "bad\nname"}).status_code == 422
    assert client.put("/api/discussions/settings", json={"auto_send_transcripts": False}).json()["auto_send_transcripts"] is False
    stored = json.loads(world["conn"].execute("SELECT value FROM settings WHERE key = 'discussions_settings'").fetchone()[0])
    assert stored["auto_send_transcripts"] is False


def test_settings_survive_a_damaged_stored_value(tmp_path):
    world = discussion_world(tmp_path, "x")
    world["conn"].execute("INSERT INTO settings (key, value) VALUES ('discussions_settings', ?)", (json.dumps({"auto_send_transcripts": "maybe", "voice": 5}),))
    world["conn"].commit()
    shown = world["client"].get("/api/discussions/settings").json()
    assert shown["auto_send_transcripts"] is False and shown["voice"] == "hannah"


# ---------- the 9.1 script fixture ----------

def load_script() -> tuple[list[str], list[str]]:
    import re

    text = (Path(__file__).parent / "fixtures" / "voice_script.txt").read_text(encoding="utf-8")
    body, _, tail = text.partition("## Technical terms")
    utterances = [re.sub(r"^\d+\.\s*", "", line) for line in body.splitlines() if re.match(r"^\d+\.\s", line)]
    terms = [line.strip() for line in tail.splitlines()[1:] if line.strip() and not line.startswith("#")]
    return utterances, terms


def norm(text: str) -> str:
    import re

    return " ".join(re.sub(r"[^\w\s]", " ", text.lower().replace("-", " ")).split())


def test_the_voice_script_has_30_utterances_and_40_terms_each_spoken_and_no_private_terms():
    from pia.discuss.privacy import has_private_term

    utterances, terms = load_script()
    assert len(utterances) == 30 and len(terms) == 40 and len({t.lower() for t in terms}) == 40
    spoken = norm(" ".join(utterances))
    missing = [t for t in terms if norm(t) not in spoken]
    assert missing == []
    assert not has_private_term((Path(__file__).parent / "fixtures" / "voice_script.txt").read_text(encoding="utf-8"))
    assert all(10 <= len(u.split()) <= 40 and not any(ch.isdigit() for ch in u) for u in utterances)


def test_a_password_protects_the_speech_and_settings_endpoints(tmp_path):
    from pia.server import auth

    speech = ScriptedSpeech()
    world = discussion_world(tmp_path, "x", speech=speech)
    auth.set_password(world["conn"], "correct horse battery")
    assert post(world).status_code == 401 and speech.calls == []
    assert world["client"].get("/api/discussions/settings").status_code == 401
    assert world["client"].put("/api/discussions/settings", json={"auto_send_transcripts": True}).status_code == 401
    world["client"].post("/api/login", json={"password": "correct horse battery"})
    assert post(world).status_code == 200 and world["client"].get("/api/discussions/settings").status_code == 200
