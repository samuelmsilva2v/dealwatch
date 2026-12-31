from pathlib import Path

import pytest
from pydantic import ValidationError

from dealwatch.config import load_config, load_secrets
from dealwatch.storage import Storage

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self, t: float = 1_750_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_example_config_loads():
    cfg = load_config(ROOT / "config.example.yaml")
    assert cfg.models.triage == "claude-haiku-5-5"
    assert cfg.limits.judge_per_hour == 20 and cfg.limits.judge_per_day == 100
    assert [w.name for w in cfg.watches] == ["TV OLED/QLED", "Fone com ANC"]
    assert cfg.watch("Fone com ANC").max_price_brl == 1500 and cfg.watch("x") is None


def test_watches_are_validated():
    from dealwatch.config import AppConfig

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"watches": []})  # at least one
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"watches": [{"name": "TV", "keywords": []}]})  # needs keywords
    dup = {"name": "TV", "keywords": ["tv"]}
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"watches": [dup, dup]})  # unique names


def test_secrets_from_env_and_missing():
    env = {
        "TG_API_ID": "123",
        "TG_API_HASH": "h",
        "BOT_TOKEN": "t",
        "BOT_CHAT_ID": "42",
        "ANTHROPIC_API_KEY": "sk-secret-xyz",
    }
    s = load_secrets(env)
    assert s.tg_api_id == 123 and s.bot_chat_id == 42
    assert "sk-secret-xyz" not in repr(s)  # secrets never printed
    with pytest.raises(ValidationError):
        load_secrets({"TG_API_ID": "1"})


def test_dedupe_window_and_price_change():
    clock = Clock()
    st = Storage(clock=clock)
    assert not st.is_duplicate("k", 100.0, 48)
    st.mark_seen("k", 100.0)
    assert st.is_duplicate("k", 100.0, 48)
    assert not st.is_duplicate("k", 90.0, 48)  # price changed
    clock.t += 49 * 3600
    assert not st.is_duplicate("k", 100.0, 48)  # window expired
    st.mark_seen("k", 100.0)
    st.forget("k")
    assert not st.is_duplicate("k", 100.0, 48)


def test_counters_and_last():
    st = Storage(clock=Clock())
    st.log_evaluation(stage="prefilter", decision="discarded")
    st.log_evaluation(stage="judge", decision="bad", text="TV ruim")
    st.log_evaluation(stage="judge", decision="great", notified=True)
    st.log_api_call(
        purpose="judge", model="m", input_tokens=10, output_tokens=5, web_searches=1, cost_usd=0.02
    )
    c = st.day_counters()
    assert c["stages"] == {"prefilter": 1, "judge": 2}
    assert c["notified"] == 1
    assert c["cost_usd"] == pytest.approx(0.02)
    assert st.judge_calls_since(3600) == 1 and st.judge_calls_today() == 1
    last = st.last_evaluations()
    assert [r["decision"] for r in last] == ["great", "bad"]  # prefilter discards excluded


def test_pause_state():
    st = Storage()
    assert not st.is_paused()
    st.set_paused(True)
    assert st.is_paused()
    st.set_paused(False)
    assert not st.is_paused()


def test_judge_limit_can_only_be_turned_off_with_the_local_model():
    from dealwatch.config import AppConfig
    from dealwatch.notifier import format_status

    raw = {"watches": [{"name": "TV", "keywords": ["tv"]}], "limits": {"judge_limit": False}}
    local = AppConfig.model_validate(raw)
    assert not local.limits.judge_limit and "sem limite" in format_status(Storage(), local.limits)
    paid = AppConfig.model_validate({**raw, "provider": "anthropic"})
    assert paid.limits.judge_limit and "0/100 hoje" in format_status(Storage(), paid.limits)
