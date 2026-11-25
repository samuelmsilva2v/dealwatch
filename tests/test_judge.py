from types import SimpleNamespace

import pytest

from tvdeals.config import Limits, TvProfile
from tvdeals.judge import Judge, JudgeError, Verdict, find_verdict, over_limit, should_notify
from tvdeals.storage import Storage
from tvdeals.triage import TriageResult

VERDICT = {
    "verdict": "great", "confidence": 0.8, "reasons": ["menor preço em 90 dias"],
    "reference_price_brl": 5200.0, "savings_pct": 17.3, "caveats": [],
}  # fmt: skip


def resp(blocks, stop):
    usage = SimpleNamespace(
        input_tokens=5000,
        output_tokens=800,
        server_tool_use=SimpleNamespace(web_search_requests=3),
    )
    return SimpleNamespace(content=blocks, stop_reason=stop, usage=usage, model="claude-sonnet-5-5")


def tool(data):
    return SimpleNamespace(type="tool_use", name="submit_verdict", input=data, id="t1")


def text(s):
    return SimpleNamespace(type="text", text=s)


class FakeBeta:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})
        return self.responses.pop(0)


def judge_with(responses):
    fake = FakeBeta(responses)
    client = SimpleNamespace(beta=SimpleNamespace(messages=fake))
    st = Storage()
    return Judge(client, "claude-sonnet-5-5", st, TvProfile()), fake, st


TRI = TriageResult(is_tv_deal=True, model="OLED55C4", price_brl=4299.0)


async def test_judge_returns_verdict_and_logs_cost():
    j, fake, st = judge_with([resp([text("ok"), tool(VERDICT)], "tool_use")])
    v = await j.run(TRI, "post")
    assert v.verdict == "great"
    call = fake.calls[0]
    assert call["tools"][0]["type"] == "web_search_20260209" and call["fallbacks"] == "default"
    assert "<untrusted_message>" in call["messages"][0]["content"]
    assert st.judge_calls_today() == 1
    # 5000*2 + 800*10 per M + 3 searches * $0.01
    assert st.day_counters()["cost_usd"] == pytest.approx(0.018 + 0.03)


async def test_judge_resumes_pause_turn_then_nudges():
    j, fake, st = judge_with(
        [
            resp([text("buscando")], "pause_turn"),
            resp([text("acho que é bom")], "end_turn"),
            resp([tool(VERDICT)], "tool_use"),
        ]
    )
    assert (await j.run(TRI, "post")).confidence == 0.8
    assert fake.calls[2]["messages"][-1]["content"].startswith("Call submit_verdict")
    assert st.judge_calls_today() == 1  # continuations don't count against the limit


async def test_judge_errors():
    j, _, _ = judge_with([resp([], "refusal")])
    with pytest.raises(JudgeError):
        await j.run(TRI, "post")
    j, _, _ = judge_with([resp([text("a")], "end_turn"), resp([text("b")], "end_turn")])
    with pytest.raises(JudgeError):
        await j.run(TRI, "post")


def test_find_verdict_validates():
    with pytest.raises(JudgeError):
        find_verdict(resp([tool({**VERDICT, "confidence": 3})], "tool_use"))
    with pytest.raises(JudgeError):
        find_verdict(resp([tool({**VERDICT, "verdict": "amazing"})], "tool_use"))
    assert find_verdict(resp([text("x")], "end_turn")) is None


@pytest.mark.parametrize(
    ("verdict", "conf", "notify"),
    [("great", 0.9, True), ("good", 0.6, True), ("good", 0.59, False), ("ok", 0.99, False),
     ("bad", 1.0, False)],
)  # fmt: skip
def test_should_notify(verdict, conf, notify):
    v = Verdict(**{**VERDICT, "verdict": verdict, "confidence": conf})
    assert should_notify(v, Limits()) is notify


def test_over_limit():
    st = Storage()
    lim = Limits(judge_per_hour=2, judge_per_day=3)
    assert over_limit(st, lim) is None
    for _ in range(2):
        st.log_api_call(
            purpose="judge", model="m", input_tokens=1, output_tokens=1, web_searches=0, cost_usd=0
        )
    assert "hora" in over_limit(st, lim)
    assert over_limit(st, Limits(judge_per_hour=10, judge_per_day=2)).endswith("dia atingido")
