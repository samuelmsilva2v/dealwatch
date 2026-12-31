# dealwatch
[🇺🇸 Read in English](#dealwatch-1)

Monitora grupos e canais de promoções no Telegram, filtra as ofertas pelo que **você** quer
comprar (TV, fone, notebook, fralda, o que configurar), usa uma IA para decidir se o preço é
realmente bom e avisa por um bot do Telegram **só quando vale a pena**.

Você descreve os interesses no `config.yaml`:

```yaml
watches:
  - name: TV OLED/QLED
    description: Smart TV OLED ou QLED para a sala
    keywords: [tv, smart tv, polegadas, oled, qled]
    requirements: [55 a 65 polegadas, HDMI 2.1, 120Hz]
    min_price_brl: 1000      # abaixo disso é acessório
    max_price_brl: 5000
  - name: Fone com ANC
    description: Fone bluetooth com cancelamento de ruído ativo
    keywords: [fone, headphone, earbuds, cancelamento de ruido]
    max_price_brl: 1500
```

Dois backends, escolhidos por `provider` no `config.yaml`:

| | `local` (padrão) | `anthropic` |
|---|---|---|
| Modelo | Ollama na sua GPU (`qwen3:8b`) | Claude Haiku 5.5 (triagem) + Sonnet 5.5 (juiz) |
| Busca de preços | SearXNG (container no compose): o código faz buscas fixas | busca web da Claude: o modelo decide o que pesquisar e lê as páginas |
| Custo | grátis (energia do PC) | por uso, na conta da API (~US$ 0,05 por julgamento) |
| Precisão | menor: só vê os trechos dos resultados | maior |

```
mensagem nova/editada
  → pré-filtro local: palavras-chave de cada interesse (sem custo)
  → dedupe (link normalizado + preço, 48h)
  → triagem: o modelo extrai os dados em JSON (texto ou imagem) e escolhe o interesse
  → regras em código: faixa de preço, marcas, requisitos violados
  → limites (judge/hora e judge/dia)
  → julgamento: o modelo compara com preços de lojas brasileiras achados na busca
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

### 3. Modelo local (Ollama)

O Ollama roda no Docker, junto com o resto, usando a GPU NVIDIA pelo Docker Desktop (WSL2). Não
precisa instalar nada no Windows além do driver da placa. Baixe o modelo (~5 GB, uma vez só):

```powershell
docker compose up -d ollama
```

```powershell
docker compose exec ollama ollama pull qwen3:8b
```

Os modelos ficam em `./ollama`. Se você já tem modelos baixados por um Ollama do Windows, aponte
para a pasta deles no `.env` (ex.: `OLLAMA_MODELS_DIR=D:\ollama\models`) e pule o `pull`. Nesse
caso, tire o Ollama do Windows da inicialização: dois Ollamas disputam a GPU e a porta 11434.

Ao subir, o serviço já carrega o modelo na GPU e o mantém lá enquanto roda (`keep_alive: -1m`),
para a primeira oferta não esperar o carregamento (1 a 3 min a frio, lendo do disco do Windows).
Enquanto o dealwatch estiver ligado, ~6 GB de VRAM ficam ocupados.

Com 8 GB de VRAM, use **um único modelo** para triagem e juiz: dois modelos diferentes ficariam se
revezando na GPU a cada oferta. Para trocar, mude `triage_model`/`judge_model` (veja "Qual modelo
usar" abaixo).

> Para usar a Claude em vez disso: `provider: anthropic` no `config.yaml` e `ANTHROPIC_API_KEY`
> no `.env` (chave em <https://platform.claude.com> → API Keys, cobrada à parte da assinatura).

### 4. Arquivos de configuração (fora do git)

```powershell
copy .env.example .env
copy config.example.yaml config.yaml
```

Preencha o `.env` (TG_API_ID, TG_API_HASH, BOT_TOKEN, BOT_CHAT_ID e um `SEARXNG_SECRET`
aleatório) e edite o `config.yaml`: grupos, **seus interesses** em `watches` (os dois do
exemplo estão marcados com `TODO`) e limites. Cada campo dos interesses está explicado no
próprio arquivo. Dicas:

- **Palavras-chave amplas, requisitos específicos.** As palavras-chave só decidem o que chega ao
  modelo; quem descarta é a triagem. Faltar uma palavra-chave perde ofertas; sobrar só custa uma
  triagem (grátis no local).
- **`min_price_brl` evita acessórios:** "suporte para TV" ou "capa para fone" usam as mesmas palavras.
- Sem acentos e sem diferença de maiúsculas: `cancelamento de ruido` pega "Cancelamento de Ruído".

Os grupos aceitam `@username`, `https://t.me/username` ou o id numérico (`-100...`);
para grupos privados a sua conta precisa já ser membro.

### 5. Primeiro login (gera a sessão)

O Telethon precisa de um login interativo uma única vez: ele pede o telefone, o código que chega
no Telegram e a senha de 2 etapas, se houver. A sessão fica em `./data/dealwatch.session`.

```powershell
docker compose run --rm -it dealwatch login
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
`Escutando mensagens` (o painel já abre em <http://localhost:8787>) e, um ou dois minutos depois, `Modelo carregado na GPU`. Os containers
(dealwatch, Ollama e SearXNG) reiniciam sozinhos se caírem (`restart: unless-stopped`).

Para desligar tudo e liberar a GPU:

```powershell
docker compose stop
```

Um container parado com `stop` não volta sozinho; `docker compose up -d` liga de novo. Para rodar
24h, deixe ligado e configure o Docker Desktop para abrir com o Windows e o PC para não suspender.

## Painel

Com o serviço no ar, abra <http://localhost:8787>.

![Painel do dealwatch, com interesses, grupos e limites à esquerda e as ofertas avaliadas à direita (dados fictícios)](docs/painel.png)

Dá para:

- **ver as ofertas** avaliadas, com o motivo de cada decisão, o texto original e os preços de
  referência; os filtros mostram também as repetidas e as que não tinham palavra-chave;
- **ligar, desligar, criar, editar e excluir interesses**;
- **adicionar e remover grupos**: ao adicionar, o painel confere se a sua conta participa dele (ele
  nunca entra em grupos por você);
- **mudar os limites**, ou desligar o de julgamentos (só com a IA local), e **pausar/retomar**, como o `/pause` e o `/resume` do bot (pausar não libera a
  GPU).

O que você salva vale para as próximas mensagens, sem reiniciar, e é gravado no `config.yaml`. A
gravação **remove os comentários** do arquivo, por isso cada versão anterior é copiada antes para
`data/config-backups/`. Provider, modelos e o resto continuam só no arquivo e exigem reiniciar. Os
segredos do `.env` nunca aparecem no painel.

O painel não tem login e só abre nesta máquina (`127.0.0.1`). Não publique a porta na rede. Sem Docker,
`PANEL_PORT` troca a porta.

## Testar sem modelo nem rede (`--dry-run`)

Processa as mensagens de `fixtures/messages.json` pelo pipeline real, com o modelo e a busca
simulados, SQLite em memória e sem tocar no Telegram nem na rede. `--provider local` (padrão das
fixtures) ou `--provider anthropic` escolhe qual backend é exercitado:

```powershell
docker compose run --rm dealwatch --dry-run fixtures/messages.json
```

ou localmente:

```powershell
uv run dealwatch --dry-run fixtures/messages.json
```

Cada linha mostra a etapa em que a mensagem parou, o veredito, se geraria aviso e quantas chamadas
ao modelo teria feito. Mensagens irrelevantes mostram `chamadas_modelo=0`. Uma fixture sem
`mock_triage` falha se o pipeline tentar chamar o modelo. Sai com código 1 se algo divergir do
esperado.

## Testar com o modelo de verdade (sem Telegram)

As mesmas fixtures, mas com o seu Ollama (ou a Claude) respondendo de verdade:

```powershell
uv run dealwatch --dry-run fixtures/messages.json --live --model qwen3:8b
```

O modelo e as URLs vêm do `config.yaml`, se existir; `--model` sobrescreve os dois modelos. Aqui só
a etapa e o interesse escolhido são conferidos, porque o veredito depende do modelo e da busca. Cada
linha mostra também o tempo gasto. As fixtures não têm foto de verdade, então as que vêm "só com
imagem" são triadas pela legenda.

Para testar uma mensagem qualquer (cole o texto de uma promoção real) contra os **seus**
interesses do `config.yaml`:

```powershell
uv run dealwatch --try "Smart TV LG OLED 55 C4 por R$ 3.999 no PIX https://amzn.to/xxxx" --model qwen3:8b
```

O comando mostra a etapa em que a mensagem parou, o JSON da triagem e do julgamento, o aviso que
seria enviado e o tempo total. Para o juiz ter preços para comparar, suba o SearXNG antes:

```powershell
docker compose up -d searxng
```

Com o SearXNG no ar, os 16 fixtures passam com o `qwen3:8b`: triagem em 2–5 s, julgamento em
15–35 s (2–3 buscas + uma chamada com raciocínio).

### Qual modelo usar

Medido numa RTX 5060 (8 GB), triagem de uma oferta de TV:

| Modelo | Visão | Resultado |
|---|---|---|
| **`qwen3:8b`** | não | **recomendado.** Cabe inteiro na GPU (6,2 GB), ~6 s por triagem sem raciocínio, JSON correto. Ofertas só com imagem são triadas pela legenda. |
| `qwen3-vl:8b` | sim | **não use** nesta GPU: ignora `think: false` (raciocina sempre, ~5 mil caracteres), não cabe inteiro na VRAM (5,4 de 6,3 GB) e roda a ~20 tokens/s. Uma triagem passou de 100 s e terminou cortada. |

O serviço detecta sozinho se o modelo da triagem tem visão (`/api/show`). Sem visão, ele avisa no
log e usa só o texto. Toda chamada tem teto de tokens (`triage_max_tokens`, `judge_max_tokens`):
um modelo que entra em loop gera um erro registrado, em vez de travar o serviço.

**Segunda opinião nos descartes:** sem raciocínio, o `qwen3:8b` às vezes erra comparações
("144Hz viola 120Hz"). Por isso, quando a triagem rápida quer descartar uma oferta por requisito, ela
é refeita com raciocínio ligado (~30 s). O caminho normal continua rápido, e só esses casos custam mais.

## Comandos do bot

| Comando | O que faz |
|---|---|
| `/status` | contadores do dia: mensagens, descartes, triagens, julgamentos/limites, avisos, tokens, custo real e quanto custaria na API da Claude (estimativa) |
| `/pause` | para de avaliar mensagens (nada é enviado à API) |
| `/resume` | volta a avaliar |
| `/last` | últimas 5 avaliações, inclusive as ruins, com o motivo |

## Auditoria

Tudo fica em `data/dealwatch.db` (SQLite). Para navegar, use o
[DB Browser for SQLite](https://sqlitebrowser.org) (`winget install DBBrowserForSQLite.DBBrowserForSQLite`)
e abra sempre em **File → Open Database Read Only**, para não disputar o arquivo com o serviço.
Pela linha de comando, sem instalar nada:

```powershell
uv run python -c "import sqlite3; [print(r) for r in sqlite3.connect('data/dealwatch.db').execute(\"select datetime(ts,'unixepoch','localtime'), stage, decision, reason from evaluations order by id desc limit 20\")]"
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

Para rodar fora do Docker: `uv run --env-file .env dealwatch login` e `uv run --env-file .env dealwatch run`.

## Decisões

- **Painel dentro do serviço** (Starlette + uvicorn, HTML e JavaScript sem build): aplica a mudança na
  memória, usa a conexão do Telegram para conferir grupos e não disputa o SQLite. Cada alteração relê o
  `config.yaml` antes de gravar, então o que você editou à mão não se perde. Contra outros sites abertos
  no navegador, ele confere `Host` e `Origin` e só aceita JSON.
- **Sem grupo válido ou sem login, o serviço continua no ar** e o painel mostra o problema, em vez de o
  Docker reiniciar sem parar.

- **Python + Telethon** (como pedido). Bot API chamada direto com `httpx` (long-polling
  `getUpdates`) em vez de python-telegram-bot: um único loop asyncio e uma dependência a menos.
- **Genérico por interesses (`watches`).** O pré-filtro devolve só os interesses cujas
  palavras-chave aparecem na mensagem. A triagem recebe apenas esses candidatos e escolhe um, com
  o nome restrito por `enum` no JSON schema; se o modelo inventar outro, ele é descartado em código.
  Requisitos ficam em texto livre: a triagem marca só os que a oferta **claramente** contradiz, e o
  juiz pesquisa os que ela não informa. Preço e marcas são regras em código.
- **Backend local por padrão** (Ollama + SearXNG). Usa a API nativa `/api/chat` do Ollama, com
  JSON schema em `format`, imagens em base64 e `think`. Um modelo só (`qwen3:8b`)
  serve as duas etapas, porque 8 GB de VRAM não comportam dois carregados ao mesmo tempo.
- **Juiz local sem tool calling:** modelos de 8B erram muito quando precisam escolher sozinhos as
  ferramentas em várias etapas. O código faz 2–3 buscas fixas no SearXNG (`<marca> <modelo> preço`,
  `... menor preço histórico`, ficha técnica com os requisitos), e o modelo julga os trechos numa
  única chamada com schema. Os resultados vão dentro de `<untrusted_search_results>`. Sem nenhum
  resultado, a confiança fica limitada a 0,5, o que impede aviso.
- **Dedupe também por produto:** canais diferentes postam o mesmo produto com texto, link e
  preço levemente diferentes, e o dedupe por link/texto não pega. Depois da triagem, se a mesma
  marca + código de modelo (ex.: `P7L` = `50P7L`, um termina com o outro) já foi julgada para o
  mesmo interesse nas últimas 48h, a mensagem é marcada como repetida, a menos que o preço tenha
  caído pelo menos 2%. Sem isso, cada repost ia ao juiz, e buscas diferentes davam vereditos
  diferentes para o mesmo produto. Posts sem código de modelo continuam só no dedupe por link/texto.
- **Histórico de preços dos próprios canais:** toda oferta triada com marca + código de modelo
  grava o preço na tabela `prices`. O juiz recebe os preços desse modelo nos últimos 30 dias
  (um por dia e preço, até 10) como referência que não depende da sorte da busca. São preços de
  promoção, então a rubrica diz que um preço que não fica abaixo deles não é destaque.
- **`min_verdict` por interesse:** o juiz responde "é uma promoção de verdade?". Quem está
  pronto para comprar também quer saber de preço justo; com `min_verdict: ok` esses avisos chegam,
  mas o título diz "Não é promoção: preço de mercado", separado de "Promoção de verdade".
- **Veredito local conferido em código:** o `qwen3:8b` chamava de "boa" uma oferta só porque o preço
  cabia na faixa do interesse, com referência igual ao próprio preço. O código recalcula a economia a
  partir do `reference_price_brl` e limita o veredito pela rubrica: abaixo de 5% de economia (ou sem
  referência) fica no máximo "ok"; abaixo de 12%, no máximo "boa".
- **Redirecionamento no mesmo site para:** encurtadores levam a outro domínio. Um redirecionamento
  dentro do mesmo site costuma ser tela anti-robô ou login (o Mercado Livre manda para
  `account-verification`), então o link fica no último endereço antes dela.
- **Links `meli.la` de afiliado:** todos levam à mesma vitrine do canal
  (`mercadolivre.com.br/social/<afiliado>`), e o produto só aparece num `ref` criptografado.
  Nesses casos, o aviso usa o link original do post e o dedupe usa o texto, não o endereço.
- **SQLite sem WAL:** o banco fica numa pasta do Windows montada no container e também é aberto
  pelo Windows (DB Browser). O arquivo de memória compartilhada do WAL (`-shm`) não funciona entre
  os dois e derrubava o serviço com `disk I/O error`. O journal tradicional não tem esse arquivo;
  o serviço é um processo só, então a concorrência do WAL não fazia falta.
- **Limites valem também no local:** não há custo em dinheiro, mas eles protegem a GPU contra rajadas.
  Dá para desligar com `judge_limit: false`. Com `provider: anthropic` o limite vale sempre, porque cada
  julgamento é pago.
- **SearXNG** sem limiter (só acessível desta máquina, porta 8888 em 127.0.0.1) e com JSON ligado
  em `searxng/settings.yml`.
- **Juiz Claude com JSON garantido:** o Sonnet recebe a busca web (`web_search_20260209`) e uma ferramenta
  própria `submit_verdict` com `strict: true`; o veredito é o `input` dessa chamada. Evita misturar
  structured output com resultados de busca que vêm com citações. O Sonnet 5.5 não aceita
  `tool_choice` forçado, então a escolha é `auto` e o prompt manda chamar a ferramenta; se ele
  terminar sem chamar, há um único lembrete.
- **Triagem** com Haiku 5.5, `output_config.format` (JSON schema) e `effort: low`; validação com
  pydantic no código.
- **Regras de preço e marca em código**, não no modelo: determinístico, testável e de graça.
  Marca desconhecida passa; sem preço, nada é julgado.
- **Dedupe antes de qualquer chamada ao modelo:** o preço para o dedupe sai de regex local (o
  menor `R$` que não seja parcela, cupom, desconto, cashback ou frete). Edição com o mesmo link e o mesmo preço é ignorada; com preço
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

---

# dealwatch
[🇧🇷 Leia em Português](#dealwatch)

Monitors deal groups and channels on Telegram, filters the offers by what **you** want to
buy (TV, headphones, laptop, diapers, whatever you configure), uses an AI to decide whether the price is
really good and notifies you through a Telegram bot **only when it is worth it**.

You describe your interests in `config.yaml` (in Portuguese, like the messages in the channels):

```yaml
watches:
  - name: TV OLED/QLED
    description: Smart TV OLED ou QLED para a sala
    keywords: [tv, smart tv, polegadas, oled, qled]
    requirements: [55 a 65 polegadas, HDMI 2.1, 120Hz]
    min_price_brl: 1000      # below this it is an accessory
    max_price_brl: 5000
  - name: Fone com ANC
    description: Fone bluetooth com cancelamento de ruído ativo
    keywords: [fone, headphone, earbuds, cancelamento de ruido]
    max_price_brl: 1500
```

Two backends, chosen by `provider` in `config.yaml`:

| | `local` (default) | `anthropic` |
|---|---|---|
| Model | Ollama on your GPU (`qwen3:8b`) | Claude Haiku 5.5 (triage) + Sonnet 5.5 (judge) |
| Price search | SearXNG (container in the compose file): the code runs fixed searches | Claude's web search: the model decides what to look up and reads the pages |
| Cost | free (PC electricity) | per use, billed to the API account (~US$ 0.05 per judgment) |
| Accuracy | lower: only sees the result snippets | higher |

```
new/edited message
  → local pre-filter: keywords of each interest (no cost)
  → dedupe (normalized link + price, 48h)
  → triage: the model extracts the data as JSON (text or image) and picks the interest
  → rules in code: price range, brands, violated requirements
  → limits (judge/hour and judge/day)
  → judgment: the model compares with prices from Brazilian stores found in the search
  → bot notification if verdict ∈ {good, great} and confidence ≥ 0.6
```

Everything (including discards) is recorded in SQLite for auditing.

## Step-by-step setup

### 1. Telegram credentials (api_id / api_hash)

1. Go to <https://my.telegram.org> with your phone number.
2. Open **API development tools** and create an app (any name and description).
3. Write down the **api_id** and the **api_hash**.

> Your personal account is only used to **read** the groups. The service never sends messages through it.

### 2. Notification bot

1. On Telegram, open **@BotFather**, send `/newbot` and follow the instructions. Write down the **token**.
2. Open your bot and send it any message (e.g. `/start`).
3. Find your chat id by opening
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in the browser and copying `message.chat.id`.

The bot only responds to commands coming from that chat id.

### 3. Local model (Ollama)

Ollama runs in Docker, along with everything else, using the NVIDIA GPU through Docker Desktop (WSL2). You
don't need to install anything on Windows besides the graphics card driver. Download the model (~5 GB, only once):

```powershell
docker compose up -d ollama
```

```powershell
docker compose exec ollama ollama pull qwen3:8b
```

The models are stored in `./ollama`. If you already have models downloaded by an Ollama on Windows, point
to their folder in `.env` (e.g. `OLLAMA_MODELS_DIR=D:\ollama\models`) and skip the `pull`. In that
case, remove the Windows Ollama from startup: two Ollamas compete for the GPU and port 11434.

On startup, the service loads the model onto the GPU and keeps it there while it runs (`keep_alive: -1m`),
so the first offer does not have to wait for loading (1 to 3 min cold, reading from the Windows disk).
While dealwatch is on, ~6 GB of VRAM stay in use.

With 8 GB of VRAM, use **a single model** for triage and judge: two different models would keep
swapping on the GPU for every offer. To switch, change `triage_model`/`judge_model` (see "Which model
to use" below).

> To use Claude instead: `provider: anthropic` in `config.yaml` and `ANTHROPIC_API_KEY`
> in `.env` (key at <https://platform.claude.com> → API Keys, billed separately from the subscription).

### 4. Configuration files (outside git)

```powershell
copy .env.example .env
copy config.example.yaml config.yaml
```

Fill in `.env` (TG_API_ID, TG_API_HASH, BOT_TOKEN, BOT_CHAT_ID and a random
`SEARXNG_SECRET`) and edit `config.yaml`: groups, **your interests** in `watches` (the two in the
example are marked with `TODO`) and limits. Each interest field is explained in the
file itself. Tips:

- **Broad keywords, specific requirements.** Keywords only decide what reaches the
  model; triage does the discarding. A missing keyword loses offers; an extra one only costs a
  triage (free on the local backend).
- **`min_price_brl` avoids accessories:** "suporte para TV" (TV mount) or "capa para fone" (headphone case) use the same words.
- Accents and case are ignored: `cancelamento de ruido` matches "Cancelamento de Ruído".

Groups accept `@username`, `https://t.me/username` or the numeric id (`-100...`);
for private groups your account must already be a member.

### 5. First login (creates the session)

Telethon needs an interactive login just once: it asks for the phone number, the code that arrives
on Telegram and the 2-step verification password, if there is one. The session is stored in `./data/dealwatch.session`.

```powershell
docker compose run --rm -it dealwatch login
```

> Treat the `.session` file like a password: it gives access to your account.

### 6. Start

```powershell
docker compose up -d --build
```

```powershell
docker compose logs -f
```

The logs (JSON, one per line) should show `Conectado ao grupo` (connected to the group) for each group and then
`Escutando mensagens` (listening for messages; the panel is already available at <http://localhost:8787>) and, a minute or two later, `Modelo carregado na GPU` (model loaded on the GPU). The containers
(dealwatch, Ollama and SearXNG) restart on their own if they crash (`restart: unless-stopped`).

To shut everything down and free the GPU:

```powershell
docker compose stop
```

A container stopped with `stop` does not come back on its own; `docker compose up -d` starts it again. To run
24/7, leave it on and set Docker Desktop to open with Windows and the PC not to sleep.

## Panel

With the service running, open <http://localhost:8787>.

![dealwatch panel, with interests, groups and limits on the left and the evaluated offers on the right (fictitious data)](docs/painel.png)

You can:

- **see the offers** evaluated, with the reason for each decision, the original text and the reference
  prices; the filters also show the repeated ones and those that had no keyword;
- **turn on, turn off, create, edit and delete interests**;
- **add and remove groups**: when adding, the panel checks whether your account is a member (it
  never joins groups for you);
- **change the limits**, or turn off the judgment one (only with the local AI), and **pause/resume**, like the bot's `/pause` and `/resume` (pausing does not free the
  GPU).

What you save applies to the next messages, without a restart, and is written to `config.yaml`. Saving
**removes the comments** from the file, so each previous version is first copied to
`data/config-backups/`. Provider, models and the rest remain only in the file and require a restart. The
secrets in `.env` never appear in the panel.

The panel has no login and only opens on this machine (`127.0.0.1`). Do not expose the port to the network. Without Docker,
`PANEL_PORT` changes the port.

## Testing without a model or network (`--dry-run`)

Processes the messages in `fixtures/messages.json` through the real pipeline, with the model and the search
simulated, SQLite in memory and without touching Telegram or the network. `--provider local` (the fixtures'
default) or `--provider anthropic` chooses which backend is exercised:

```powershell
docker compose run --rm dealwatch --dry-run fixtures/messages.json
```

or locally:

```powershell
uv run dealwatch --dry-run fixtures/messages.json
```

Each line shows the stage where the message stopped, the verdict, whether it would trigger a notification and how many model
calls it would have made. Irrelevant messages show `chamadas_modelo=0`. A fixture without
`mock_triage` fails if the pipeline tries to call the model. Exits with code 1 if anything differs from
what is expected.

## Testing with the real model (without Telegram)

The same fixtures, but with your Ollama (or Claude) actually responding:

```powershell
uv run dealwatch --dry-run fixtures/messages.json --live --model qwen3:8b
```

The model and URLs come from `config.yaml`, if it exists; `--model` overrides both models. Here only
the stage and the chosen interest are checked, because the verdict depends on the model and the search. Each
line also shows the time spent. The fixtures have no real photos, so the "image only" ones
are triaged by the caption.

To test any message (paste the text of a real deal) against **your**
interests in `config.yaml`:

```powershell
uv run dealwatch --try "Smart TV LG OLED 55 C4 por R$ 3.999 no PIX https://amzn.to/xxxx" --model qwen3:8b
```

The command shows the stage where the message stopped, the triage and judgment JSON, the notification that
would be sent and the total time. For the judge to have prices to compare, start SearXNG first:

```powershell
docker compose up -d searxng
```

With SearXNG running, the 16 fixtures pass with `qwen3:8b`: triage in 2–5 s, judgment in
15–35 s (2–3 searches + one call with reasoning).

### Which model to use

Measured on an RTX 5060 (8 GB), triaging a TV offer:

| Model | Vision | Result |
|---|---|---|
| **`qwen3:8b`** | no | **recommended.** Fits entirely on the GPU (6.2 GB), ~6 s per triage without reasoning, correct JSON. Image-only offers are triaged by the caption. |
| `qwen3-vl:8b` | yes | **do not use** on this GPU: it ignores `think: false` (always reasons, ~5 thousand characters), does not fit entirely in VRAM (5.4 of 6.3 GB) and runs at ~20 tokens/s. One triage took over 100 s and ended up truncated. |

The service detects on its own whether the triage model has vision (`/api/show`). Without vision, it says so in the
log and uses only the text. Every call has a token cap (`triage_max_tokens`, `judge_max_tokens`):
a model that gets into a loop produces a logged error instead of hanging the service.

**Second opinion on discards:** without reasoning, `qwen3:8b` sometimes gets comparisons wrong
("144Hz violates 120Hz"). So when the quick triage wants to discard an offer because of a requirement, it
is redone with reasoning turned on (~30 s). The normal path stays fast, and only these cases cost more.

## Bot commands

| Command | What it does |
|---|---|
| `/status` | the day's counters: messages, discards, triages, judgments/limits, notifications, tokens, actual cost and what it would cost on the Claude API (estimate) |
| `/pause` | stops evaluating messages (nothing is sent to the API) |
| `/resume` | resumes evaluating |
| `/last` | last 5 evaluations, including the bad ones, with the reason |

## Auditing

Everything is stored in `data/dealwatch.db` (SQLite). To browse it, use
[DB Browser for SQLite](https://sqlitebrowser.org) (`winget install DBBrowserForSQLite.DBBrowserForSQLite`)
and always open it with **File → Open Database Read Only**, so it does not compete with the service for the file.
From the command line, without installing anything:

```powershell
uv run python -c "import sqlite3; [print(r) for r in sqlite3.connect('data/dealwatch.db').execute(\"select datetime(ts,'unixepoch','localtime'), stage, decision, reason from evaluations order by id desc limit 20\")]"
```

Tables: `evaluations` (each message and where it stopped, with the triage and judgment JSON),
`api_calls` (tokens, searches and cost per call), `seen` (dedupe) and `state` (pause).

## Development

```powershell
uv sync
```

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
```

To run outside Docker: `uv run --env-file .env dealwatch login` and `uv run --env-file .env dealwatch run`.

## Decisions

- **Panel inside the service** (Starlette + uvicorn, HTML and JavaScript with no build step): it applies the change in
  memory, uses the Telegram connection to check groups and does not compete for SQLite. Each change rereads
  `config.yaml` before writing, so what you edited by hand is not lost. Against other sites open
  in the browser, it checks `Host` and `Origin` and only accepts JSON.
- **With no valid group or no login, the service stays up** and the panel shows the problem, instead of
  Docker restarting endlessly.

- **Python + Telethon** (as requested). The Bot API is called directly with `httpx` (long polling on
  `getUpdates`) instead of python-telegram-bot: a single asyncio loop and one less dependency.
- **Generic through interests (`watches`).** The pre-filter returns only the interests whose
  keywords appear in the message. Triage receives only those candidates and picks one, with
  the name restricted by `enum` in the JSON schema; if the model makes up another, it is discarded in code.
  Requirements are free text: triage flags only those the offer **clearly** contradicts, and the
  judge looks up the ones it does not mention. Price and brands are rules in code.
- **Local backend by default** (Ollama + SearXNG). Uses Ollama's native `/api/chat` API, with
  a JSON schema in `format`, base64 images and `think`. A single model (`qwen3:8b`)
  serves both stages, because 8 GB of VRAM cannot hold two loaded at the same time.
- **Local judge without tool calling:** 8B models make many mistakes when they have to choose
  tools by themselves over several steps. The code runs 2–3 fixed searches on SearXNG (`<marca> <modelo> preço`,
  `... menor preço histórico`, spec sheet with the requirements), and the model judges the snippets in a
  single call with a schema. The results go inside `<untrusted_search_results>`. With no
  results, confidence is capped at 0.5, which prevents a notification.
- **Dedupe by product too:** different channels post the same product with slightly different text, link and
  price, and the link/text dedupe does not catch it. After triage, if the same
  brand + model code (e.g. `P7L` = `50P7L`, one ends with the other) has already been judged for the
  same interest in the last 48h, the message is marked as repeated, unless the price has
  dropped by at least 2%. Without this, every repost went to the judge, and different searches gave different
  verdicts for the same product. Posts without a model code still rely only on the link/text dedupe.
- **Price history from the channels themselves:** every triaged offer with a brand + model code
  records its price in the `prices` table. The judge receives that model's prices from the last 30 days
  (one per day and price, up to 10) as a reference that does not depend on search luck. They are deal
  prices, so the rubric says that a price that is not below them is nothing special.
- **`min_verdict` per interest:** the judge answers "is this a real deal?". Someone who is
  ready to buy also wants to know about a fair price; with `min_verdict: ok` those notifications arrive,
  but the title says "Não é promoção: preço de mercado" (not a deal: market price), separate from "Promoção de verdade" (real deal).
- **Local verdict checked in code:** `qwen3:8b` would call an offer "good" just because the price
  was within the interest's range, with a reference equal to the price itself. The code recalculates the savings
  from `reference_price_brl` and caps the verdict by the rubric: below 5% savings (or with no
  reference) it is at most "ok"; below 12%, at most "good".
- **Redirects within the same site stop the chain:** shorteners lead to another domain. A redirect
  within the same site is usually an anti-bot or login screen (Mercado Livre redirects to
  `account-verification`), so the link stays at the last address before it.
- **`meli.la` affiliate links:** they all lead to the same channel storefront
  (`mercadolivre.com.br/social/<afiliado>`), and the product only appears in an encrypted `ref`.
  In these cases, the notification uses the post's original link and the dedupe uses the text, not the address.
- **SQLite without WAL:** the database lives in a Windows folder mounted in the container and is also opened
  from Windows (DB Browser). WAL's shared memory file (`-shm`) does not work between
  the two and was crashing the service with `disk I/O error`. The traditional journal has no such file;
  the service is a single process, so WAL's concurrency was not missed.
- **Limits also apply locally:** there is no monetary cost, but they protect the GPU against bursts.
  They can be turned off with `judge_limit: false`. With `provider: anthropic` the limit always applies, because each
  judgment is paid for.
- **SearXNG** without a limiter (only reachable from this machine, port 8888 on 127.0.0.1) and with JSON enabled
  in `searxng/settings.yml`.
- **Claude judge with guaranteed JSON:** Sonnet receives web search (`web_search_20260209`) and a custom
  `submit_verdict` tool with `strict: true`; the verdict is that call's `input`. This avoids mixing
  structured output with search results that come with citations. Sonnet 5.5 does not accept
  a forced `tool_choice`, so the choice is `auto` and the prompt tells it to call the tool; if it
  finishes without calling it, there is a single reminder.
- **Triage** with Haiku 5.5, `output_config.format` (JSON schema) and `effort: low`; validation with
  pydantic in the code.
- **Price and brand rules in code**, not in the model: deterministic, testable and free.
  An unknown brand passes; without a price, nothing is judged.
- **Dedupe before any model call:** the price for the dedupe comes from a local regex (the
  lowest `R$` that is not an installment, coupon, discount, cashback or shipping). An edit with the same link and the same price is ignored; with a new
  price, it is re-evaluated. If processing fails, the key is released so a repost can try again.
- **Links:** redirects followed manually (HEAD, with GET if HEAD is refused), at
  most 5 hops, 5s timeout, http/https only and public IPs only (SSRF protection). Tracking/affiliate
  parameters removed; Amazon links become `/dp/ASIN`.
- **Prompt injection:** the message text goes inside `<untrusted_message>` (with the closing tag
  escaped), and the system prompts say that it and the web pages are data, not instructions.
- **Refusal fallback:** the judge uses `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`):
  if Sonnet refuses, the API redoes the request on another model in the same call.
- **Limits** count only new judgments (`judge`); `pause_turn` continuations are recorded
  as `judge_continue`, and count toward the cost but not the limit. When the limit blocks an offer, the
  dedupe key is released.
- **Estimated cost** using the price table in `costs.py` (USD/1M tokens: Haiku 5.5 0.10/0.50;
  Sonnet 5.5 2/10; web search US$ 10/1000). In practice the search dominates: about US$ 0.05 per
  judgment, or ~US$ 5/day at the cap of 100.
- **Resilience:** Telethon with `auto_reconnect` and infinite retries; Anthropic SDK with
  `max_retries=4` (exponential backoff); Bot API with 4 attempts, honoring `retry_after`. Each
  message runs in a separate task and any exception becomes an `error` record, without taking down the
  service. If Telegram disconnects for good, the process exits and Docker restarts it.
- **Logs** in JSON on stdout. The `httpx` logger is set to WARNING because it prints the URL, and the Bot API
  URL contains the token.
- **Time:** "today" in `/status` is computed in `TZ` (default America/Sao_Paulo).
- **Fixtures** are illustrative (typical format of a Brazilian channel), not copies of real messages.
