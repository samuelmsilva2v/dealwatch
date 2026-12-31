from types import SimpleNamespace

import pytest

from dealwatch.config import Limits, Watch
from dealwatch.judge import Judge, JudgeError, Verdict, find_verdict, over_limit, should_notify
from dealwatch.storage import Storage
from dealwatch.triage import TriageResult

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
    return Judge(client, "claude-sonnet-5-5", st), fake, st


TRI = TriageResult(is_deal=True, watch="TV", model="OLED55C4", price_brl=4299.0)
WATCH = Watch(name="TV", description="Smart TV OLED", keywords=["tv"], requirements=["HDMI 2.1"])


async def test_judge_returns_verdict_and_logs_cost():
    j, fake, st = judge_with([resp([text("ok"), tool(VERDICT)], "tool_use")])
    v = await j.run(TRI, "post", WATCH)
    assert v.verdict == "great"
    call = fake.calls[0]
    assert call["tools"][0]["type"] == "web_search_20260209" and call["fallbacks"] == "default"
    prompt = call["messages"][0]["content"]
    assert "<untrusted_message>" in prompt and "HDMI 2.1" in prompt  # watch goes to the judge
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
    assert (await j.run(TRI, "post", WATCH)).confidence == 0.8
    assert fake.calls[2]["messages"][-1]["content"].startswith("Call submit_verdict")
    assert st.judge_calls_today() == 1  # continuations don't count against the limit


async def test_judge_errors():
    j, _, _ = judge_with([resp([], "refusal")])
    with pytest.raises(JudgeError):
        await j.run(TRI, "post", WATCH)
    j, _, _ = judge_with([resp([text("a")], "end_turn"), resp([text("b")], "end_turn")])
    with pytest.raises(JudgeError):
        await j.run(TRI, "post", WATCH)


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
    assert should_notify(v, Limits(), Watch(name="W", keywords=["w"])) is notify


@pytest.mark.parametrize(
    ("verdict", "conf", "notify"),
    [("ok", 0.7, True), ("ok", 0.5, False), ("bad", 1.0, False)],
)  # fmt: skip
def test_watch_can_ask_for_fair_prices(verdict, conf, notify):
    v = Verdict(**{**VERDICT, "verdict": verdict, "confidence": conf})
    watch = Watch(name="W", keywords=["w"], min_verdict="ok")
    assert should_notify(v, Limits(), watch) is notify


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
    assert over_limit(st, Limits(judge_limit=False, judge_per_hour=0, judge_per_day=0)) is None
