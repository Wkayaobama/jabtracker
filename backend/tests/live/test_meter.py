"""The run's own bookkeeping: what a Claude call cost, and when to stop.

No key needed. These make sure the numbers in the report can be trusted
before a run that costs money relies on them.
"""
import json

import httpx
import pytest
from anthropic import AsyncAnthropic

from tests.live import meter, models
from tests.live.judge import CLEAR, FLAG, Judgement
from tests.live.meter import BudgetExceeded, Call, Ledger

MESSAGE = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
    "content": [{"type": "tool_use", "id": "toolu_1", "name": "record_job_postings", "input": {"jobs": []}}],
    "stop_reason": "tool_use", "stop_sequence": None,
    "usage": {"input_tokens": 1200, "output_tokens": 300},
}

# The shape of a streamed reply: usage arrives in message_start and message_delta.
STREAM = "\n".join(
    [
        'event: message_start',
        'data: {"type":"message_start","message":{"id":"msg_2","type":"message","role":"assistant",'
        '"model":"claude-haiku-5-5","content":[],"stop_reason":null,"usage":{"input_tokens":850,"output_tokens":1}}}',
        '',
        'event: content_block_start',
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
        '',
        'event: content_block_delta',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Lead with Kubernetes."}}',
        '',
        'event: content_block_stop',
        'data: {"type":"content_block_stop","index":0}',
        '',
        'event: message_delta',
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":42}}',
        '',
        'event: message_stop',
        'data: {"type":"message_stop"}',
        '',
    ]
)


def client_for(ledger: Ledger, handler) -> AsyncAnthropic:
    return AsyncAnthropic(
        api_key="sk-ant-test", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), event_hooks=ledger.hooks()),
    )


def test_the_cheapest_model_is_chosen_from_the_price_list(monkeypatch):
    monkeypatch.delenv("LIVE_CLAUDE_MODEL", raising=False)
    assert models.CHEAPEST == "claude-haiku-5-5" == models.model()
    assert models.PRICES[models.CHEAPEST] < models.PRICES[models.APP_DEFAULT]
    monkeypatch.setenv("LIVE_CLAUDE_MODEL", "claude-sonnet-4-6")
    assert models.model() == "claude-sonnet-4-6"


def test_cost_is_tokens_times_list_price():
    assert models.cost_usd("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.60)
    assert models.cost_usd("claude-haiku-5-5", 12_000, 3_000) == pytest.approx(0.0012 + 0.0015)
    assert models.cost_usd("claude-sonnet-4-6", 12_000, 3_000) == pytest.approx(0.036 + 0.045)
    assert models.cost_usd("claude-haiku-4-5-20251001", 1_000_000, 0) == pytest.approx(1.0)   # dated snapshot
    assert models.cost_usd("some-future-model", 1, 1) is None                                 # never guessed
    assert models.usd(0.00123) == "$0.0012" and models.usd(2.5) == "$2.50" and models.usd(None) == "price unknown"


def test_the_key_is_read_from_the_dedicated_variable_first(monkeypatch):
    for name in models.KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    assert not models.available() and models.api_key() == ""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "general")
    assert models.api_key() == "general"
    monkeypatch.setenv("JABTRACKER_ANTHROPIC_API_KEY", " dedicated ")
    assert models.api_key() == "dedicated" and models.available()


async def test_a_call_is_recorded_with_the_usage_the_api_reported(tmp_path):
    ledger = Ledger(path=tmp_path / "calls.jsonl")
    ledger.current_test = "some_test"
    client = client_for(ledger, lambda request: httpx.Response(200, json=MESSAGE))

    await client.messages.create(
        model="claude-haiku-5-5", max_tokens=100, tools=[{"name": "t", "input_schema": {"type": "object"}}],
        messages=[{"role": "user", "content": "hi"}],
    )

    (call,) = ledger.calls
    assert (call.purpose, call.model, call.status, call.streamed) == ("extract", "claude-haiku-5-5", 200, False)
    assert (call.input_tokens, call.output_tokens, call.stop_reason) == (1200, 300, "tool_use")
    assert call.cost_usd == pytest.approx(1200 * 0.10 / 1e6 + 300 * 0.50 / 1e6)
    assert call.test == "some_test" and call.latency_ms >= 0
    assert json.loads((tmp_path / "calls.jsonl").read_text())["input_tokens"] == 1200
    assert ledger.cost_usd == pytest.approx(call.cost_usd)


async def test_a_streamed_call_is_recorded_from_the_streams_own_events():
    ledger = Ledger()
    client = client_for(
        ledger, lambda request: httpx.Response(200, text=STREAM, headers={"content-type": "text/event-stream"})
    )

    async with client.messages.stream(
        model="claude-haiku-5-5", max_tokens=100, messages=[{"role": "user", "content": "hi"}]
    ) as stream:
        text = "".join([chunk async for chunk in stream.text_stream])

    assert text == "Lead with Kubernetes."                     # the app still gets its answer
    (call,) = ledger.calls
    assert (call.purpose, call.streamed, call.status) == ("chat", True, 200)
    assert (call.input_tokens, call.output_tokens, call.stop_reason) == (850, 42, "end_turn")


async def test_a_refused_call_is_recorded_as_an_error_and_costs_nothing():
    ledger = Ledger()
    error = {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
    client = client_for(ledger, lambda request: httpx.Response(401, json=error))

    with pytest.raises(Exception):
        await client.messages.create(model="claude-haiku-5-5", max_tokens=10, messages=[{"role": "user", "content": "x"}])

    (call,) = ledger.calls
    assert call.status == 401 and "invalid x-api-key" in call.error
    assert (call.input_tokens, call.output_tokens, call.cost_usd) == (0, 0, 0.0)


async def test_the_run_stops_itself_at_its_limits(monkeypatch):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=MESSAGE)

    # A limit on the number of calls...
    monkeypatch.setattr(meter, "MAX_CALLS", 2)
    ledger = Ledger()
    client = client_for(ledger, handler)
    ask = dict(model="claude-haiku-5-5", max_tokens=10, messages=[{"role": "user", "content": "x"}])
    await client.messages.create(**ask)
    await client.messages.create(**ask)
    with pytest.raises(Exception) as refused:
        await client.messages.create(**ask)
    assert "live run stopped" in str(refused.value.__cause__ or refused.value)
    assert len(sent) == 2                                       # the third request never left

    # ...and one on money.
    monkeypatch.setattr(meter, "MAX_CALLS", 1000)
    monkeypatch.setattr(meter, "MAX_COST_USD", 0.001)
    ledger = Ledger()
    ledger.add(Call(purpose="extract", model="claude-haiku-5-5", status=200, input_tokens=20_000, output_tokens=0))
    with pytest.raises(BudgetExceeded, match=r"\$0.00 spent|spent"):
        ledger.check_budget()


def test_review_bands():
    def band(score):
        return Judgement("x", score, "", None, "m", 0.0, 0).band

    assert band(0.0) == band(CLEAR) == f"<= {CLEAR}: pass"
    assert band(FLAG) == band(1.0) == f">= {FLAG}: flag"
    assert "unsure" in band((CLEAR + FLAG) / 2)
    assert band(None) == "no answer"
    assert Judgement("pass", 0.1, "", None, "m", 0.0, 0).flagged is False
    for verdict in ("flag", "unsure", "no answer"):
        assert Judgement(verdict, None, "", None, "m", 0.0, 0).flagged is True
