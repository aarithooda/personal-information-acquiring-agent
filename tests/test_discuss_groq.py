"""GroqClient.stream_chat and Meter.stream_chat, against httpx.MockTransport and the M0 fixtures (no network)."""

import json
from pathlib import Path

import httpx
import pytest

from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import GroqClient, LLMRateLimited, LLMTooLarge, LLMUnavailable

FIXTURES = Path(__file__).parent / "fixtures" / "discussions"
STREAM = (FIXTURES / "chat_stream_chunks.txt").read_text(encoding="utf-8")
ERRORS = json.loads((FIXTURES / "groq_errors.json").read_text(encoding="utf-8"))
MESSAGES = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]


def chunk(delta=None, finish=None, **extra) -> str:
    body = {"choices": [{"index": 0, "delta": delta if delta is not None else {}, "finish_reason": finish}], **extra}
    return f"data: {json.dumps(body)}\n\n"


def sse(*parts: str, done=True) -> httpx.Response:
    return httpx.Response(200, content=("".join(parts) + ("data: [DONE]\n\n" if done else "")).encode(), headers={"content-type": "text/event-stream"})


def make(handler, **kwargs):
    seen: list[httpx.Request] = []
    sleeps: list[float] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request, len(seen))

    http = httpx.Client(transport=httpx.MockTransport(recording))
    return GroqClient("gsk_TESTKEY", http, sleep=sleeps.append, **kwargs), seen, sleeps


def stream(client, **overrides):
    args = dict(model="m", messages=MESSAGES, max_tokens=300)
    args.update(overrides)
    return client.stream_chat(**args)


class Dying(httpx.SyncByteStream):
    """A response body that delivers some bytes and then fails, like a connection dropping mid-stream."""

    def __init__(self, text: str):
        self.text = text

    def __iter__(self):
        yield self.text.encode()
        raise httpx.ReadError("connection reset")


def test_the_recorded_stream_yields_only_the_answer_text_and_reports_usage():
    client, seen, _ = make(lambda r, n: httpx.Response(200, content=STREAM.encode()))
    pieces = list(stream(client, reasoning_effort="low"))
    assert "".join(pieces) == "v)."  # the reasoning deltas ("Answer: eigenvalue is") are never yielded
    assert not any("eigen" in piece or "Answer" in piece for piece in pieces)
    assert client.last_usage == {"input_tokens": 82, "output_tokens": 73} and client.last_finish_reason == "stop"
    body = json.loads(seen[0].content)
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True} and body["max_completion_tokens"] == 300
    assert body["reasoning_effort"] == "low" and body["messages"] == MESSAGES and body["temperature"] == 0.6
    assert seen[0].headers["authorization"] == "Bearer gsk_TESTKEY"


def test_usage_falls_back_to_the_groq_extension_field():
    usage = {"prompt_tokens": 11, "completion_tokens": 7}
    client, _, _ = make(lambda r, n: sse(chunk({"content": "ok"}), chunk(finish="stop", x_groq={"usage": usage})))
    assert list(stream(client)) == ["ok"] and client.last_usage == {"input_tokens": 11, "output_tokens": 7}


def test_a_reply_cut_off_by_the_token_limit_is_marked_not_failed():
    client, _, _ = make(lambda r, n: sse(chunk({"content": "partial"}), chunk(finish="length")))
    assert list(stream(client)) == ["partial"] and client.last_finish_reason == "length"


def test_omits_reasoning_effort_when_none():
    client, seen, _ = make(lambda r, n: sse(chunk({"content": "x"}, finish="stop")))
    list(stream(client, reasoning_effort=None))
    assert "reasoning_effort" not in json.loads(seen[0].content)


def test_a_429_within_the_allowed_wait_is_waited_out_and_reported_before_retrying():
    def handler(request, n):
        if n == 1:
            return httpx.Response(429, headers={"retry-after": "3"}, json=ERRORS["tpm_429"])
        return sse(chunk({"content": "hello"}, finish="stop"))

    client, seen, sleeps = make(handler)
    waits: list[float] = []
    assert list(stream(client, on_wait=waits.append, max_wait=20)) == ["hello"]
    assert waits == [3.0] and len(seen) == 2 and sum(sleeps) == pytest.approx(3.0)


def test_the_wait_comes_from_the_message_when_the_header_is_missing():
    def handler(request, n):
        return httpx.Response(429, json=ERRORS["tpm_429"]) if n == 1 else sse(chunk({"content": "ok"}, finish="stop"))

    client, _, _ = make(handler)
    waits: list[float] = []
    assert list(stream(client, on_wait=waits.append, max_wait=60)) == ["ok"] and waits == [pytest.approx(46.5975)]


def test_a_429_asking_for_more_than_the_limit_is_a_retryable_error_without_waiting():
    client, seen, sleeps = make(lambda r, n: httpx.Response(429, headers={"retry-after": "47"}, json=ERRORS["tpm_429"]))
    with pytest.raises(LLMRateLimited) as caught:
        list(stream(client, max_wait=20))
    assert caught.value.retry_after == 47.0 and len(seen) == 1 and sleeps == []


def test_repeated_429s_stop_once_the_total_wait_would_pass_the_limit():
    client, seen, _ = make(lambda r, n: httpx.Response(429, headers={"retry-after": "8"}, json=ERRORS["tpm_429"]))
    with pytest.raises(LLMRateLimited):
        list(stream(client, max_wait=20))
    assert len(seen) == 3  # 8 s + 8 s waited, a third would reach 24 s


def test_stop_during_a_rate_limit_wait_ends_quietly():
    client, seen, _ = make(lambda r, n: httpx.Response(429, headers={"retry-after": "5"}, json=ERRORS["tpm_429"]))
    assert list(stream(client, cancelled=lambda: True, max_wait=20)) == [] and len(seen) == 1


def test_413_is_reported_as_too_large():
    client, seen, _ = make(lambda r, n: httpx.Response(413, json=ERRORS["request_too_large_413"]))
    with pytest.raises(LLMTooLarge):
        list(stream(client))
    assert len(seen) == 1


def test_server_errors_and_network_errors_are_retried_before_the_first_byte_only():
    def handler(request, n):
        if n == 1:
            return httpx.Response(503)
        if n == 2:
            raise httpx.ConnectError("no route")
        return sse(chunk({"content": "ok"}, finish="stop"))

    client, seen, sleeps = make(handler)
    assert list(stream(client)) == ["ok"] and len(seen) == 3 and len(sleeps) == 2


def test_gives_up_after_the_retries_and_never_leaks_the_key():
    client, seen, _ = make(lambda r, n: httpx.Response(500))
    with pytest.raises(LLMUnavailable) as caught:
        list(stream(client))
    assert len(seen) == 3 and "gsk_" not in str(caught.value)


def test_other_client_errors_are_not_retried():
    client, seen, _ = make(lambda r, n: httpx.Response(400, json=ERRORS["bad_request_400"]))
    with pytest.raises(LLMUnavailable, match="HTTP 400"):
        list(stream(client))
    assert len(seen) == 1


def test_a_connection_lost_mid_reply_raises_with_the_partial_text_and_is_not_retried():
    first = chunk({"content": "Half "}) + chunk({"content": "a "})
    client, seen, _ = make(lambda r, n: httpx.Response(200, stream=Dying(first)))
    received = []
    with pytest.raises(LLMUnavailable) as caught:
        for piece in stream(client):
            received.append(piece)
    assert received == ["Half ", "a "] and caught.value.partial == "Half a " and len(seen) == 1


def test_a_stream_that_just_ends_is_a_failure_with_its_partial_text():
    client, _, _ = make(lambda r, n: sse(chunk({"content": "Truncated"}), done=False))
    with pytest.raises(LLMUnavailable) as caught:
        list(stream(client))
    assert caught.value.partial == "Truncated" and "ended before" in str(caught.value)


def test_an_error_object_in_the_stream_is_a_failure():
    client, _, _ = make(lambda r, n: sse(chunk({"content": "So far"}), 'data: {"error": {"message": "upstream exploded"}}\n\n'))
    with pytest.raises(LLMUnavailable, match="upstream exploded") as caught:
        list(stream(client))
    assert caught.value.partial == "So far"


def test_an_unreadable_chunk_is_a_failure_not_a_crash():
    client, _, _ = make(lambda r, n: sse(chunk({"content": "ok"}), "data: {not json\n\n"))
    with pytest.raises(LLMUnavailable, match="unreadable"):
        list(stream(client))


# ---------- the meter ----------

CONFIG = ModelConfig(prices={"m": {"provider": "groq", "input": 1.0, "output": 2.0}})


def test_the_meter_records_the_provider_usage_for_a_finished_stream():
    client, _, _ = make(lambda r, n: httpx.Response(200, content=STREAM.encode()))
    meter = Meter(client, CONFIG).for_task("discuss")
    assert "".join(meter.stream_chat(model="m", messages=MESSAGES, max_tokens=50)) == "v)."
    (record,) = meter.records
    assert (record.task, record.ok, record.input_tokens, record.output_tokens) == ("discuss", True, 82, 73)
    assert record.cost_usd == pytest.approx((82 * 1.0 + 73 * 2.0) / 1e6) and record.unit == "tokens"


def test_a_stopped_stream_is_still_charged_by_estimate_and_its_connection_released():
    text = chunk({"content": "a" * 360}) + chunk({"content": "b" * 360}) + chunk(finish="stop") + "data: [DONE]\n\n"
    client, _, _ = make(lambda r, n: httpx.Response(200, content=text.encode()))
    meter = Meter(client, CONFIG).for_task("discuss")
    stream_ = meter.stream_chat(model="m", messages=MESSAGES, max_tokens=50)
    assert next(stream_) == "a" * 360
    stream_.close()
    (record,) = meter.records
    assert record.ok and record.output_tokens > 90 and record.input_tokens > 0 and record.cost_usd > 0


def test_a_failed_stream_is_recorded_as_a_failure():
    client, _, _ = make(lambda r, n: httpx.Response(500))
    meter = Meter(client, CONFIG).for_task("discuss")
    with pytest.raises(LLMUnavailable):
        list(meter.stream_chat(model="m", messages=MESSAGES, max_tokens=50))
    (record,) = meter.records
    assert record.ok is False and "HTTP 500" in record.error


def test_flushed_usage_lands_in_the_table_with_its_unit():
    from tests.platform_helpers import make_db

    conn = make_db()
    client, _, _ = make(lambda r, n: httpx.Response(200, content=STREAM.encode()))
    meter = Meter(client, CONFIG).for_task("discuss")
    list(meter.stream_chat(model="m", messages=MESSAGES, max_tokens=50))
    meter.flush(conn)
    row = conn.execute("SELECT task, input_tokens, output_tokens, unit, quantity FROM llm_usage").fetchone()
    assert tuple(row) == ("discuss", 82, 73, "tokens", 0.0)
