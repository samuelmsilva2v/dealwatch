import json
from pathlib import Path

import pytest

from dealwatch.config import AppConfig, Limits, Watch
from dealwatch.dedupe import UrlResolver
from dealwatch.fakes import FakeAnthropic
from dealwatch.judge import Verdict
from dealwatch.listener import IncomingMessage
from dealwatch.main import build_pipeline, dry_run
from dealwatch.notifier import ConsoleNotifier, brl, command_reply, format_deal
from dealwatch.storage import Storage
from dealwatch.triage import TriageResult

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "messages.json"
DATA = json.loads(FIXTURES.read_text(encoding="utf-8"))


@pytest.mark.parametrize("provider", ["local", "anthropic"])
async def test_dry_run_fixtures_match_expectations(capsys, provider):
    assert await dry_run(str(FIXTURES), provider) == 0
    n = len(DATA["messages"])
    assert f"{n}/{n} conforme esperado" in capsys.readouterr().out


def make_pipeline():
    storage = Storage()
    claude = FakeAnthropic()
    notifier = ConsoleNotifier()
    cfg = AppConfig.model_validate({**DATA["config"], "provider": "anthropic"})
    return (
        build_pipeline(cfg, storage, UrlResolver(offline=True), notifier, claude=claude),
        claude,
        storage,
    )


def fixture(fid):
    return next(m for m in DATA["messages"] if m["id"] == fid)


async def test_image_is_sent_to_triage():
    pipe, claude, _ = make_pipeline()
    fx = fixture("tv_so_imagem_com_legenda")
    claude.next = {"triage": fx["mock_triage"], "judge": fx["mock_judge"]}

    async def load():
        return b"\xff\xd8img"

    await pipe.process(IncomingMessage("c", 1, fx["text"], has_image=True, load_image=load))
    kind, req = claude.requests[0]
    assert kind == "triage"
    assert req["messages"][0]["content"][0]["type"] == "image"


async def test_pipeline_survives_errors_and_allows_retry():
    pipe, claude, storage = make_pipeline()
    fx = fixture("tv_texto_otima")
    msg = IncomingMessage("c", 1, fx["text"], urls=["https://amazon.com.br/dp/B0CYZ5QK1M"])
    claude.next = {}  # triage will raise
    out = await pipe.process(msg)
    assert out.stage == "error"
    # the failed message did not poison dedupe: same post is processed again
    claude.next = {"triage": fx["mock_triage"], "judge": fx["mock_judge"]}
    out = await pipe.process(msg)
    assert out.stage == "judge" and out.notified
    assert pipe.notifier.sent and "Abrir oferta" in pipe.notifier.sent[0]


async def test_paused_makes_no_calls():
    pipe, claude, storage = make_pipeline()
    storage.set_paused(True)
    out = await pipe.process(IncomingMessage("c", 1, "Smart TV OLED 55 R$ 3.000"))
    assert out.stage == "paused" and claude.requests == []


async def test_limit_blocks_judge():
    pipe, claude, storage = make_pipeline()
    pipe.cfg.limits.judge_per_hour = 0
    fx = fixture("tv_preco_de_mercado")
    claude.next = {"triage": fx["mock_triage"]}  # judge must not be called
    out = await pipe.process(IncomingMessage("c", 1, fx["text"]))
    assert out.stage == "limit" and out.watch == "TV OLED/QLED"


async def test_triage_only_sees_candidate_watches():
    pipe, claude, _ = make_pipeline()
    fx = fixture("fone_anc_boa")
    claude.next = {"triage": fx["mock_triage"], "judge": fx["mock_judge"]}
    await pipe.process(IncomingMessage("c", 1, fx["text"]))
    req = claude.requests[0][1]
    assert req["output_config"]["format"]["schema"]["properties"]["watch"]["anyOf"][0]["enum"] == [
        "Fone com ANC"
    ]


def test_format_deal_escapes_untrusted_fields():
    t = TriageResult(
        is_deal=True, product="<b>TV LG</b>", model="C4", price_brl=4299.9,
        specs=["55 <polegadas>"], store="Loja & Cia", url='https://x.com/?a=1&b="2"',
    )  # fmt: skip
    v = Verdict(
        verdict="good", confidence=0.7, reasons=["<script>"], reference_price_brl=5000,
        savings_pct=14, caveats=[],
    )  # fmt: skip
    msg = format_deal(t, v, Watch(name="TV & cia", keywords=["tv"]))
    assert "&lt;b&gt;TV LG" in msg and "&lt;script&gt;" in msg and "Loja &amp; Cia" in msg
    assert "55 &lt;polegadas&gt;" in msg and "TV &amp; cia" in msg
    assert "R$ 4.299,90" in msg and "14% abaixo" in msg
    assert 'href="https://x.com/?a=1&amp;b=&quot;2&quot;"' in msg


def test_brl():
    assert brl(1234567.5) == "R$ 1.234.567,50" and brl(None) == "?"


def test_commands():
    st = Storage()
    lim = Limits()
    assert "PAUSADO" not in command_reply("/status", st, lim)
    command_reply("/pause", st, lim)
    assert st.is_paused() and "PAUSADO" in command_reply("/status@meubot", st, lim)
    command_reply("/resume", st, lim)
    assert not st.is_paused()
    assert command_reply("/last", st, lim) == "Nenhuma avaliação ainda."
    st.log_evaluation(stage="judge", decision="bad", reason="caro", triage={"brand": "LG"})
    assert "bad" in command_reply("/last", st, lim)
    assert "/status" in command_reply("/xyz", st, lim)


def test_live_check_rules():
    from dealwatch.main import live_check
    from dealwatch.pipeline import Outcome

    def ok(stage, exp, notified=False, watch=None, image=False):
        return live_check(Outcome(stage, "x", notified=notified, watch=watch), exp, image)[0]

    assert ok("prefilter", {"stage": "prefilter"})
    assert not ok("triage", {"stage": "prefilter"})  # free stages must match exactly
    assert not ok("judge", {"stage": "duplicate"})
    assert ok("judge", {"stage": "profile", "notified": False})  # rejected later: fine
    assert not ok("judge", {"stage": "profile", "notified": False}, notified=True)
    assert ok("judge", {"stage": "judge", "notified": True, "watch": "TV"}, watch="TV")
    assert not ok("profile", {"stage": "judge", "notified": True, "watch": "TV"}, watch="TV")
    assert ok("profile", {"stage": "judge", "notified": True}, image=True)  # price only in photo
    assert not ok("error", {"stage": "judge", "notified": False})


async def test_affiliate_showcase_link_is_not_used():
    # meli.la links of different products all land on the same /social/<affiliate> page
    pipe, claude, _ = make_pipeline()

    class Showcase:
        async def resolve(self, url):
            return "https://mercadolivre.com.br/social/canal?forceInApp=true"

    pipe.resolver = Showcase()
    fx = fixture("tv_texto_otima")
    claude.next = {"triage": {**fx["mock_triage"], "url": None}, "judge": fx["mock_judge"]}
    first = IncomingMessage("c", 1, fx["text"], urls=["https://meli.la/AAA"])
    other = IncomingMessage(
        "c", 2, fx["text"].replace("OLED", "QLED"), urls=["https://meli.la/BBB"]
    )
    assert (await pipe.process(first)).notified
    claude.next["triage"] = {**claude.next["triage"], "model": "QN55Q80D"}  # another product
    assert (await pipe.process(other)).stage != "duplicate"  # same showcase, same price
    assert 'href="https://meli.la/AAA"' in pipe.notifier.sent[0]


async def test_repost_of_judged_product_skips_the_judge():
    # three channels, three texts, model written "P7L" or "50P7L": one judgment, one notice
    pipe, claude, _ = make_pipeline()
    fx = fixture("tv_texto_otima")
    tri = {**fx["mock_triage"], "url": None, "brand": "TCL", "model": "50P7L", "price_brl": 3999.0}
    claude.next = {"triage": tri, "judge": fx["mock_judge"]}
    assert (await pipe.process(IncomingMessage("a", 1, "TV TCL 50P7L R$ 3.999"))).notified
    claude.next["triage"] = {**tri, "model": "P7l", "brand": "Tcl", "price_brl": 4010.0}
    out = await pipe.process(IncomingMessage("b", 2, "Smart Tv Tcl P7l por R$ 4.010"))
    assert out.stage == "duplicate" and "já avaliado" in out.reason
    judged = [k for k, _ in claude.requests if k == "judge"]
    assert len(judged) == 1 and len(pipe.notifier.sent) == 1
    claude.next["triage"] = {**tri, "price_brl": 3799.0}  # 5% cheaper: worth a new look
    out = await pipe.process(IncomingMessage("c", 3, "TV TCL 50P7L agora R$ 3.799"))
    assert out.stage == "judge"
    # the judge sees the earlier channel prices of this model, not the post being judged
    judge_prompts = [r["messages"][0]["content"] for k, r in claude.requests if k == "judge"]
    assert "none recorded" in judge_prompts[0]
    assert "R$ 3999.00" in judge_prompts[-1] and "R$ 4010.00" in judge_prompts[-1]
    assert "R$ 3799.00" not in judge_prompts[-1]


def test_short_code_of_another_size_is_another_product():
    from dealwatch.pipeline import full_model_code
    from dealwatch.storage import same_model

    # "P7l" in the title, full code at the end of the post: the size makes it a different TV
    assert full_model_code("P7l", "Smart Tv Tcl 75 Polegadas P7l 120 Hz Aipq 75P7l") == "75P7l"
    assert full_model_code("P7l", "Smart Tv 50 Tcl Qled 4K P7l") == "P7l"
    assert same_model("p7l", 1722.0, "50p7l", 1731.0)  # same line, same price band
    assert not same_model("p7l", 3529.0, "50p7l", 1731.0)  # the 75" of the line
    assert not same_model("75p7l", 3529.0, "50p7l", 3529.0)  # full codes must be equal


def test_search_query_drops_notes_in_parentheses():
    from dealwatch.local import search_queries

    w = Watch(name="TV", keywords=["tv"], requirements=["tela de 50 ou 55 (não 43, 65)", "4K"])
    t = TriageResult(is_deal=True, brand="TCL", model="50P7L")
    assert search_queries(t, w)[2] == "TCL 50P7L ficha técnica tela de 50 ou 55 4K"


def test_product_key_needs_a_real_model_code():
    from dealwatch.pipeline import product_key

    assert product_key(TriageResult(is_deal=True, brand="TCL", model="50P7L")) == ("tcl", "50p7l")
    assert product_key(TriageResult(is_deal=True, brand="Philips", model='50" 4K')) is None
    assert product_key(TriageResult(is_deal=True, brand="LG", model=None)) is None
    assert product_key(TriageResult(is_deal=True, brand="Hisense", model='55" QLED HDR10')) is None


def test_fair_price_notice_says_it_is_not_a_deal():
    t = TriageResult(is_deal=True, product="TV Philips 50", price_brl=1719.0)
    v = Verdict(verdict="ok", confidence=0.7, reasons=[], reference_price_brl=1700.0,
                savings_pct=-1.1)  # fmt: skip
    msg = format_deal(t, v, Watch(name="TV", keywords=["tv"], min_verdict="ok"))
    assert "Não é promoção" in msg and "1% acima" in msg
    great = format_deal(
        t, Verdict(verdict="great", confidence=0.9, reasons=[]), Watch(name="TV", keywords=["tv"])
    )
    assert "Promoção de verdade" in great and "Não é promoção" not in great


def test_status_always_shows_the_claude_equivalent_cost():
    from dealwatch.config import Models
    from dealwatch.costs import claude_equivalent

    calls = {"triage": {"count": 78}, "triage_recheck": {"count": 50}, "judge": {"count": 10}}
    # 78 Haiku triages (~$0.0004) + 10 Sonnet judgments (~$0.16); local re-checks don't exist there
    assert claude_equivalent(calls, Models()) == pytest.approx(78 * 0.0004 + 10 * 0.16)
    cheap = claude_equivalent(calls, Models(judge="claude-haiku-5-5"))
    assert cheap == pytest.approx(78 * 0.0004 + 10 * 0.046)  # 4 searches ($0.04) dominate
    st = Storage()
    st.log_api_call(
        purpose="triage", model="ollama:qwen3:8b", input_tokens=700, output_tokens=200,
        web_searches=0, cost_usd=0.0,
    )  # fmt: skip
    status = command_reply("/status", st, Limits(), Models())
    assert "Custo real: US$ 0.0000" in status and "Na API da Claude seria: ~US$ 0.00" in status
