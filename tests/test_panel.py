import asyncio
from types import SimpleNamespace

import httpx
import pytest
import yaml
from telethon.tl.types import Channel, ChatPhotoEmpty

from dealwatch.config import load_config
from dealwatch.listener import IncomingMessage, Listener
from dealwatch.panel import Panel
from dealwatch.pipeline import Pipeline
from dealwatch.storage import Storage
from dealwatch.triage import TriageResult

CONFIG = """
provider: local
local: {base_url: "http://localhost:11434", triage_model: qwen3:8b}
groups: ["@um"]   # a comment
watches:
  - {name: TV OLED/QLED, keywords: [tv], max_price_brl: 5000}
  - {name: Fone, keywords: [fone]}
"""


def channel(id, title, left=False):
    return Channel(id=id, title=title, photo=ChatPhotoEmpty(), date=None, left=left)


class FakeClient:
    known = {
        "@um": channel(1, "Canal Um"),
        "@dois": channel(2, "Canal Dois"),
        "https://t.me/dois": channel(2, "Canal Dois"),
        "@fora": channel(3, "Não participo", left=True),
    }

    def __init__(self, authorized=True):
        self.handlers = []
        self.authorized = authorized
        self.connected = False
        self.gone = asyncio.Event()

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return SimpleNamespace(bot=False)

    async def get_entity(self, group):
        if group not in self.known:
            raise ValueError("no entity")
        return self.known[group]

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))

    def remove_event_handler(self, callback):
        self.handlers = [h for h in self.handlers if h[0] != callback]

    async def run_until_disconnected(self):
        await self.gone.wait()


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")  # as in docker-compose
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    cfg = load_config(path)
    storage = Storage()
    pipeline = Pipeline(cfg, storage, None, None, None, None)
    bot = SimpleNamespace(limits=cfg.limits)
    client = FakeClient()
    listener = Listener(client, cfg.groups, pipeline.process)
    running = asyncio.create_task(listener.run())
    while not listener.ready:
        await asyncio.sleep(0)
    panel = Panel(path, tmp_path / "backups", storage, pipeline, bot, listener)
    transport = httpx.ASGITransport(app=panel.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as http:
        yield SimpleNamespace(**locals())
    running.cancel()


def saved(env):
    return yaml.safe_load(env.path.read_text(encoding="utf-8"))


async def test_page_and_state(env):
    page = await env.http.get("/")
    assert page.status_code == 200 and "frame-ancestors 'none'" in str(page.headers)
    assert (await env.http.get("/static/app.js")).status_code == 200
    state = (await env.http.get("/api/state")).json()
    assert state["problem"] is None and not state["paused"]
    assert state["groups"] == [{"id": "@um", "title": "Canal Um", "error": None}]


async def test_watch_edit_applies_live_and_is_saved_with_backup(env):
    watch = {"name": "TV grande", "keywords": ["televisão"], "min_price_brl": 1000}
    r = await env.http.put("/api/watches", json={"original": "TV OLED/QLED", "watch": watch})
    assert r.status_code == 200
    assert [w.name for w in env.pipeline.prefilter.candidates("Televisao 55")] == ["TV grande"]
    raw = saved(env)
    assert raw["watches"][0] == watch
    # the container URL from the environment must not leak into the file
    assert raw["local"] == {"base_url": "http://localhost:11434", "triage_model": "qwen3:8b"}
    [backup] = (env.tmp_path / "backups").iterdir()
    assert backup.read_text(encoding="utf-8") == CONFIG


async def test_new_disable_and_delete_watch(env):
    new = {"original": None, "watch": {"name": "Fralda", "keywords": ["fralda"]}}
    assert (await env.http.put("/api/watches", json=new)).status_code == 200
    assert (await env.http.put("/api/watches", json=new)).status_code == 400  # same name
    off = {"name": "Fralda", "enabled": False}
    assert (await env.http.put("/api/watches/enabled", json=off)).status_code == 200
    assert env.pipeline.prefilter.candidates("fralda R$ 50") == []
    assert saved(env)["watches"][2]["enabled"] is False
    for name, status in (("Fralda", 200), ("Fralda", 404), ("Fone", 200), ("TV OLED/QLED", 400)):
        r = await env.http.request("DELETE", "/api/watches", json={"name": name})
        assert r.status_code == status, name  # the last one cannot be deleted
    assert [w["name"] for w in saved(env)["watches"]] == ["TV OLED/QLED"]


async def test_invalid_changes_leave_everything_as_it_was(env):
    bad = [
        ("PUT", "/api/watches", {"original": None, "watch": {"name": "X", "keywords": []}}),
        (
            "PUT",
            "/api/watches",
            {
                "original": None,
                "watch": {"name": "X", "keywords": ["x"], "min_price_brl": 9, "max_price_brl": 1},
            },
        ),
        ("PUT", "/api/limits", {"min_confidence": 2}),
        ("POST", "/api/groups", {"group": " "}),
        ("POST", "/api/groups", {"group": "@nao_existe"}),
        ("POST", "/api/groups", {"group": "@fora"}),
        ("POST", "/api/groups", {"group": "@um"}),
    ]
    for method, url, body in bad:
        r = await env.http.request(method, url, json=body)
        assert r.status_code == 400 and r.json()["error"], body
    assert env.path.read_text(encoding="utf-8") == CONFIG


async def test_hand_edits_are_kept_and_broken_file_is_not_overwritten(env):
    by_hand = CONFIG.replace("max_price_brl: 5000", "max_price_brl: 7000")
    env.path.write_text(by_hand, encoding="utf-8")
    limits = {"judge_per_hour": 5, "judge_per_day": 50, "min_confidence": 0.7, "dedupe_hours": 24}
    limits["judge_limit"] = False
    assert (await env.http.put("/api/limits", json=limits)).status_code == 200
    assert env.pipeline.cfg.watches[0].max_price_brl == 7000
    assert saved(env)["watches"][0]["max_price_brl"] == 7000 and saved(env)["limits"] == limits
    assert env.bot.limits is env.pipeline.cfg.limits and env.bot.limits.judge_per_hour == 5
    env.path.write_text("watches: [", encoding="utf-8")
    assert (await env.http.put("/api/limits", json=limits)).status_code == 409
    assert env.path.read_text(encoding="utf-8") == "watches: ["


async def test_groups_change_live(env):
    assert (await env.http.post("/api/groups", json={"group": "@dois"})).status_code == 200
    same = await env.http.post("/api/groups", json={"group": "https://t.me/dois"})
    assert same.status_code == 400  # same channel written another way
    assert saved(env)["groups"] == ["@um", "@dois"]
    assert len(env.client.handlers) == 2  # new + edited, replaced and not piled up
    for group in ("@um", "@dois"):
        r = await env.http.request("DELETE", "/api/groups", json={"group": group})
        assert r.status_code == 200
    # an empty chat filter would listen to every chat of the account
    assert env.client.handlers == []
    assert "Nenhum grupo válido" in r.json()["problem"]


async def test_requests_from_other_sites_are_refused(env):
    body = {"paused": True}
    evil = {"Origin": "https://evil.example"}
    assert (await env.http.post("/api/pause", json=body, headers=evil)).status_code == 403
    form = {"Content-Type": "text/plain"}
    r = await env.http.post("/api/pause", content='{"paused": true}', headers=form)
    assert r.status_code == 415
    r = await env.http.get("/api/state", headers={"Host": "evil.example"})
    assert r.status_code == 400
    assert not env.storage.is_paused()
    same = {"Origin": "http://localhost:8787"}
    r = await env.http.post("/api/pause", json=body, headers=same)
    assert r.json()["paused"] and env.storage.is_paused()


async def test_deals_filters_and_detail(env):
    tri = {
        "is_deal": True,
        "watch": "Fone",
        "product": "Fone X",
        "brand": "Marca",
        "model": "FX100",
    }
    judge = {"verdict": "good", "confidence": 0.8, "reasons": ["barato"], "caveats": []}
    log = env.storage.log_evaluation
    log(stage="prefilter", decision="discarded", text="bom dia")
    log(stage="duplicate", decision="skipped", text="de novo")
    log(stage="profile", decision="mismatch", text="caro", triage=tri)
    log(
        stage="judge", decision="good", text="Fone X", triage={**tri, "price_brl": 300.0},
        judge=judge, notified=True, chat="-1000000000001",
    )  # fmt: skip
    env.storage.record_price("marca", "fx100", 350.0, "Loja")

    async def stages(**params):
        r = await env.http.get("/api/deals", params=params)
        return [d["stage"] for d in r.json()["deals"]]

    assert await stages() == ["judge", "profile"]
    assert await stages(duplicates=1, prefiltered=1) == [
        "judge", "profile", "duplicate", "prefilter",
    ]  # fmt: skip
    assert await stages(result="discarded") == ["profile"]
    assert await stages(result="good", watch="Fone") == ["judge"]
    assert await stages(result="notified") == ["judge"]
    assert await stages(watch="TV OLED/QLED") == []
    page = (await env.http.get("/api/deals", params={"limit": 1})).json()
    assert len(page["deals"]) == 1 and page["more"]
    d = (await env.http.get(f"/api/deals/{page['deals'][0]['id']}")).json()
    assert d["chat"] == "Canal Um" and d["judge"]["reasons"] == ["barato"]
    assert [h["price"] for h in d["history"]] == [350.0]
    assert (await env.http.get("/api/deals/999")).status_code == 404


async def test_without_login_the_service_stays_up_and_says_why():
    client = FakeClient(authorized=False)
    listener = Listener(client, ["@um"], None)
    task = asyncio.create_task(listener.run())
    await asyncio.sleep(0.01)
    assert not task.done() and "sem login" in listener.problem
    assert not client.connected  # session file released for `dealwatch login`
    task.cancel()


async def test_message_in_progress_finishes_with_the_old_config(env):
    pipe = env.pipeline

    class SlowTriager:
        async def run(self, *args):
            changed = pipe.cfg.model_copy(update={"watches": pipe.cfg.watches[:1]})
            pipe.apply(changed)  # the panel deletes "Fone" while the model is thinking
            return TriageResult(is_deal=True, watch="Fone")

    pipe.triager = SlowTriager()
    out = await pipe.process(IncomingMessage("c", 1, "Fone bom"))
    assert out.watch == "Fone" and out.stage == "profile"


async def test_service_starts_with_the_panel_and_ends_when_telegram_goes_away(
    tmp_path, monkeypatch
):
    from dealwatch import listener, main, notifier

    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    env = {
        "TG_API_ID": "1", "TG_API_HASH": "h", "BOT_TOKEN": "t", "BOT_CHAT_ID": "1",
        "DB_PATH": str(tmp_path / "d.db"), "PANEL_PORT": "0", "PANEL_HOST": "127.0.0.1",
    }  # fmt: skip
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    client = FakeClient()

    async def no_ollama(cfg):
        return False

    async def no_commands(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "check_ollama", no_ollama)
    monkeypatch.setattr(main, "setup_logging", lambda level: None)
    monkeypatch.setattr(listener, "build_client", lambda secrets: client)
    monkeypatch.setattr(notifier.TelegramBot, "poll_commands", no_commands)
    service = asyncio.create_task(main.run_service(str(path)))
    await asyncio.sleep(0.5)
    assert not service.done() and len(client.handlers) == 2
    client.gone.set()
    await asyncio.wait_for(service, 5)
    assert not client.connected
