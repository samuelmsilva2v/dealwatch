import json
from pathlib import Path

import pytest

from tvdeals.config import AppConfig, Limits
from tvdeals.dedupe import UrlResolver
from tvdeals.fakes import FakeAnthropic
from tvdeals.judge import Verdict
from tvdeals.listener import IncomingMessage
from tvdeals.main import build_pipeline, dry_run
from tvdeals.notifier import ConsoleNotifier, brl, command_reply, format_deal
from tvdeals.storage import Storage
from tvdeals.triage import TriageResult

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "messages.json"
DATA = json.loads(FIXTURES.read_text(encoding="utf-8"))


@pytest.mark.parametrize("provider", ["local", "anthropic"])
async def test_dry_run_fixtures_match_expectations(capsys, provider):
    assert await dry_run(str(FIXTURES), provider) == 0
    assert "13/13 conforme esperado" in capsys.readouterr().out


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
    fx = fixture("so_imagem_com_legenda")
    claude.next = {"triage": fx["mock_triage"], "judge": fx["mock_judge"]}

    async def load():
        return b"\xff\xd8img"

    await pipe.process(IncomingMessage("c", 1, fx["text"], has_image=True, load_image=load))
    kind, req = claude.requests[0]
    assert kind == "triage"
    assert req["messages"][0]["content"][0]["type"] == "image"


async def test_pipeline_survives_errors_and_allows_retry():
    pipe, claude, storage = make_pipeline()
    fx = fixture("texto_oled_otima")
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
    fx = fixture("preco_de_mercado")
    claude.next = {"triage": fx["mock_triage"]}  # judge must not be called
    out = await pipe.process(IncomingMessage("c", 1, fx["text"]))
    assert out.stage == "limit"


def test_format_deal_escapes_untrusted_fields():
    t = TriageResult(
        is_tv_deal=True, brand="<b>LG</b>", model="C4", size_inches=55, price_brl=4299.9,
        store="Loja & Cia", url='https://x.com/?a=1&b="2"',
    )  # fmt: skip
    v = Verdict(
        verdict="good", confidence=0.7, reasons=["<script>"], reference_price_brl=5000,
        savings_pct=14, caveats=[],
    )  # fmt: skip
    msg = format_deal(t, v)
    assert "&lt;b&gt;LG" in msg and "&lt;script&gt;" in msg and "Loja &amp; Cia" in msg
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
