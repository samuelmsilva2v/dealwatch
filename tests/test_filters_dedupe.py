import pytest

from dealwatch.config import Watch
from dealwatch.dedupe import UrlResolver, dedupe_key, normalize_text, strip_tracking
from dealwatch.filters import Prefilter, extract_price, extract_urls

TV = Watch(name="TV", keywords=["tv", "smart tv", "polegadas", "oled", "qled", "televisao"])
FONE = Watch(name="Fone", keywords=["fone", "headphone", "cancelamento de ruído"])
PF = Prefilter([TV, FONE])


def names(text):
    return [w.name for w in PF.candidates(text)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('🔥 Smart TV LG OLED 55" C4 por R$ 4.299', ["TV"]),
        ("Televisão Samsung 65 polegadas Crystal", ["TV"]),  # accents ignored
        ("Samsung QN90D 65'' Neo QLED", ["TV"]),
        ("Fone Sony com Cancelamento de Ruido", ["Fone"]),  # multi-word keyword, no accent
        ("Combo TV + headphone", ["TV", "Fone"]),  # can match several watches
    ],
)
def test_prefilter_matches_watches(text, expected):
    assert names(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Air fryer Mondial 4L por R$ 299",
        "Fralda Pampers tamanho G",
        "Cupom de 10% no app https://loja.com/tv-promo?ref=x",  # keyword only inside URL
        "",
    ],
)
def test_prefilter_rejects_irrelevant(text):
    assert names(text) == []


def test_prefilter_word_boundary():
    assert names("Teclado Tvoz gamer") == []
    assert names("Kit atividades criativas") == []  # 'tv' inside 'atividades' no
    assert names("Telefone sem fio") == []  # 'fone' inside 'telefone' no


def test_extract_price():
    assert extract_price("De R$ 5.999,00 por R$ 4.299,90 à vista") == 4299.90
    assert extract_price("R$3499 no pix ou 10x de R$ 379,90") == 3499.0
    assert extract_price("Pilhas por R$ 19,90") == 19.90  # cheap products work too
    assert extract_price("Fone R$ 1.349 (cupom SONY150 de R$ 150 off)") == 1349.0
    assert extract_price("Kit R$ 89,90, economize R$ 30") == 89.90
    assert extract_price("Cupom de R$ 50 em compras acima de R$ 0") is None
    assert extract_price("frete R$ 15 ou R$ 0 com Prime") is None
    assert extract_price("sem preço") is None


def test_extract_urls_strips_punctuation():
    assert extract_urls("veja: https://amzn.to/abc123. corre!") == ["https://amzn.to/abc123"]


def test_strip_tracking():
    assert (
        strip_tracking(
            "http://www.Magazineluiza.com.br/tv/p/123/?utm_source=x&seller=magalu&fbclid=1"
        )
        == "https://magazineluiza.com.br/tv/p/123?seller=magalu"
    )
    a = strip_tracking(
        "https://www.amazon.com.br/LG-OLED55C4/dp/B0CXYZ1234/ref=sr_1?tag=abc-20&th=1"
    )
    b = strip_tracking("https://amazon.com.br/gp/product/B0CXYZ1234?psc=1")
    assert a == b == "https://amazon.com.br/dp/B0CXYZ1234"


def test_dedupe_key_url_vs_text():
    assert dedupe_key("https://x.com/a", "texto A") == dedupe_key("https://x.com/a", "texto B")
    assert dedupe_key(None, "TV  LG 55!! https://a.com") == dedupe_key(None, "tv lg 55")
    assert normalize_text('Televisão  LG, 55"') == "televisao lg 55"


async def test_offline_resolver_only_normalizes():
    r = UrlResolver(offline=True)
    assert await r.resolve("https://loja.com/p?utm_campaign=x") == "https://loja.com/p"


async def test_resolver_follows_redirects_and_blocks_private(monkeypatch):
    import httpx

    import dealwatch.dedupe as d

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "sho.rt":
            return httpx.Response(301, headers={"location": "https://loja.com/tv?utm_source=tg"})
        if request.url.host == "evil.com":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
        if request.url.host == "produto.loja.com.br":  # anti-bot wall on the same site
            return httpx.Response(302, headers={"location": "https://www.loja.com.br/gz/check"})
        return httpx.Response(200)

    monkeypatch.setattr(d, "_is_public_host", lambda h: h not in {"127.0.0.1", "localhost"})
    r = UrlResolver()
    r.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    assert await r.resolve("https://sho.rt/x") == "https://loja.com/tv"
    # redirect into a private address is not followed further (kept as-is, never requested)
    assert await r.resolve("https://evil.com/x") == "https://127.0.0.1/admin"
    assert await r.resolve("https://produto.loja.com.br/tv") == "https://produto.loja.com.br/tv"
    await r.aclose()


def test_listener_collects_text_entity_and_button_urls():
    from types import SimpleNamespace

    from telethon.tl.types import MessageEntityTextUrl

    from dealwatch.listener import message_urls

    ent = MessageEntityTextUrl(offset=0, length=4, url="https://amzn.to/hidden")
    button = SimpleNamespace(url="https://sho.rt/btn")
    msg = SimpleNamespace(
        message="Pegue https://loja.com/a aqui",
        entities=[ent],
        get_entities_text=lambda: [(ent, "Pegue")],
        reply_markup=SimpleNamespace(rows=[SimpleNamespace(buttons=[button])]),
    )
    assert message_urls(msg) == [
        "https://loja.com/a",
        "https://amzn.to/hidden",
        "https://sho.rt/btn",
    ]


def test_login_prompt_rejects_bot_token(monkeypatch, capsys):
    from dealwatch.listener import ask_phone

    answers = iter(["123456:ABC-token", " +5521999999999 "])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert ask_phone() == "+5521999999999"
    assert "token de bot" in capsys.readouterr().out


def test_mercadolivre_showcase_is_a_landing_page():
    from dealwatch.dedupe import is_landing_page

    assert is_landing_page("https://mercadolivre.com.br/social/technatela?forceInApp=true")
    assert not is_landing_page("https://www.mercadolivre.com.br/tenis-nike/p/MLB123")
    assert not is_landing_page(None)
