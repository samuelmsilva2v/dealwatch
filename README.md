# tvdeals

Monitora grupos e canais de promoções no Telegram, usa a API da Claude para decidir se cada oferta
é uma boa promoção de TV para o seu perfil e avisa por um bot do Telegram **só quando vale a pena**.

```
mensagem nova/editada
  → pré-filtro local (palavras-chave, sem custo)
  → dedupe (link normalizado + preço, 48h)
  → triagem: Claude Haiku 5.5 extrai os dados em JSON (texto ou imagem)
  → perfil: regras em código (tamanho, marca, painel, teto)
  → limites de custo (judge/hora e judge/dia)
  → julgamento: Claude Sonnet 5.5 + busca web compara preços em lojas brasileiras
  → aviso no bot se verdict ∈ {good, great} e confiança ≥ 0,6
```

Tudo (inclusive descartes) fica registrado no SQLite para auditoria.

## Setup passo a passo

### 1. Credenciais do Telegram (api_id / api_hash)

1. Entre em <https://my.telegram.org> com o seu número.
2. Vá em **API development tools** e crie um app (nome e descrição livres).
3. Anote o **api_id** e o **api_hash**.

> A sua conta pessoal só é usada para **ler** os grupos. O serviço nunca envia mensagens por ela.

### 2. Bot de avisos

1. No Telegram, abra o **@BotFather**, mande `/newbot` e siga as instruções. Anote o **token**.
2. Abra o seu bot e mande qualquer mensagem (ex.: `/start`).
3. Descubra o seu chat id abrindo no navegador
   `https://api.telegram.org/bot<TOKEN>/getUpdates` e copiando o `message.chat.id`.

O bot só responde a comandos vindos desse chat id.

### 3. Chave da Anthropic

Crie uma chave em <https://platform.claude.com> → API Keys.

### 4. Arquivos de configuração (fora do git)

```powershell
copy .env.example .env
copy config.example.yaml config.yaml
```

Preencha o `.env` (TG_API_ID, TG_API_HASH, BOT_TOKEN, BOT_CHAT_ID, ANTHROPIC_API_KEY) e edite o
`config.yaml`: grupos, **seu perfil de TV** (tudo que está marcado com `TODO`), palavras-chave e
limites. Os grupos aceitam `@username`, `https://t.me/username` ou o id numérico (`-100...`);
para grupos privados a sua conta precisa já ser membro.

### 5. Primeiro login (gera a sessão)

O Telethon precisa de um login interativo uma única vez: ele pede o telefone, o código que chega
no Telegram e a senha de 2 etapas, se houver. A sessão fica em `./data/tvdeals.session`.

```powershell
docker compose run --rm -it tvdeals login
```

> Trate o arquivo `.session` como uma senha: ele dá acesso à sua conta.

### 6. Subir

```powershell
docker compose up -d --build
```

```powershell
docker compose logs -f
```

Nos logs (JSON, um por linha) devem aparecer `Conectado ao grupo` para cada grupo e depois
`Escutando mensagens`. O container reinicia sozinho (`restart: unless-stopped`).

Em NAS onde o dono da pasta `./data` não é o UID 1000, defina `UID` e `GID` no `.env`.

## Testar sem gastar nada (`--dry-run`)

Processa as mensagens de `fixtures/messages.json` pelo pipeline real, com um cliente Claude
simulado, SQLite em memória e sem tocar no Telegram nem na rede:

```powershell
docker compose run --rm tvdeals --dry-run fixtures/messages.json
```

ou localmente:

```powershell
uv run tvdeals --dry-run fixtures/messages.json
```

Cada linha mostra a etapa em que a mensagem parou, o veredito, se geraria aviso e quantas chamadas
à API teria feito. Mensagens irrelevantes mostram `chamadas_api=0`. Uma fixture sem `mock_triage`
falha se o pipeline tentar uma chamada paga. Sai com código 1 se algo divergir do esperado.

## Comandos do bot

| Comando | O que faz |
|---|---|
| `/status` | contadores do dia: mensagens, descartes, triagens, julgamentos/limites, avisos, tokens e custo estimado |
| `/pause` | para de avaliar mensagens (nada é enviado à API) |
| `/resume` | volta a avaliar |
| `/last` | últimas 5 avaliações, inclusive as ruins, com o motivo |

## Auditoria

```powershell
sqlite3 data/tvdeals.db "select datetime(ts,'unixepoch','localtime'), stage, decision, reason from evaluations order by id desc limit 20"
```

Tabelas: `evaluations` (cada mensagem e onde parou, com o JSON da triagem e do julgamento),
`api_calls` (tokens, buscas e custo por chamada), `seen` (dedupe) e `state` (pausa).

## Desenvolvimento

```powershell
uv sync
```

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
```

Para rodar fora do Docker: `uv run --env-file .env tvdeals login` e `uv run --env-file .env tvdeals run`.

## Decisões

- **Python + Telethon** (como pedido). Bot API chamada direto com `httpx` (long-polling
  `getUpdates`) em vez de python-telegram-bot: um único loop asyncio e uma dependência a menos.
- **Juiz com JSON garantido:** o Sonnet recebe a busca web (`web_search_20260209`) e uma ferramenta
  própria `submit_verdict` com `strict: true`; o veredito é o `input` dessa chamada. Evita misturar
  structured output com resultados de busca que vêm com citações. O Sonnet 5.5 não aceita
  `tool_choice` forçado, então a escolha é `auto` e o prompt manda chamar a ferramenta; se ele
  terminar sem chamar, há um único lembrete.
- **Triagem** com Haiku 5.5, `output_config.format` (JSON schema) e `effort: low`; validação com
  pydantic no código.
- **Regras de perfil em código**, não no modelo: determinístico, testável e de graça. Campos que a
  triagem não achou passam (o juiz pesquisa), exceto o preço, sem o qual nada é julgado. `must_have`
  é verificado pelo juiz, que pesquisa a ficha do modelo.
- **Painel por palavras:** `QLED` aceita "Neo QLED", `OLED` aceita "QD-OLED", `LED` não aceita "OLED".
- **Dedupe antes de qualquer chamada paga:** o preço para o dedupe sai de regex local (o menor
  `R$` ≥ 200 que não seja parcela). Edição com o mesmo link e o mesmo preço é ignorada; com preço
  novo, é reavaliada. Se o processamento falhar, a chave é liberada para uma repostagem tentar de novo.
- **Links:** redirecionamentos seguidos manualmente (HEAD, com GET se o HEAD for recusado), no
  máximo 5 saltos, timeout de 5s, só http/https e só IPs públicos (proteção contra SSRF). Parâmetros
  de tracking/afiliado removidos; links da Amazon viram `/dp/ASIN`.
- **Prompt injection:** o texto da mensagem vai dentro de `<untrusted_message>` (com o fechamento
  escapado), e os system prompts dizem que ela e as páginas da web são dados, não instruções.
- **Fallback de recusa:** o juiz usa `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`):
  se o Sonnet recusar, a API refaz o pedido em outro modelo na mesma chamada.
- **Limites** contam só julgamentos novos (`judge`); continuações de `pause_turn` são registradas
  como `judge_continue`, entram no custo mas não no limite. Quando o limite barra uma oferta, a
  chave de dedupe é liberada.
- **Custo estimado** com a tabela de preços em `costs.py` (USD/1M tokens: Haiku 5.5 0,10/0,50;
  Sonnet 5.5 2/10; busca web US$ 10/1000). Na prática a busca domina: cerca de US$ 0,05 por
  julgamento, ou ~US$ 5/dia no teto de 100.
- **Resiliência:** Telethon com `auto_reconnect` e tentativas infinitas; SDK da Anthropic com
  `max_retries=4` (backoff exponencial); Bot API com 4 tentativas, respeitando `retry_after`. Cada
  mensagem roda numa task separada e qualquer exceção vira um registro `error`, sem derrubar o
  serviço. Se o Telegram desconectar de vez, o processo sai e o Docker reinicia.
- **Logs** em JSON no stdout. O logger do `httpx` fica em WARNING porque ele imprime a URL, e a URL
  da Bot API contém o token.
- **Horário:** "hoje" no `/status` é calculado em `TZ` (padrão America/Sao_Paulo).
- **Fixtures** são ilustrativas (formato típico de canal BR), não mensagens reais copiadas.
