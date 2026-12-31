# dealwatch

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
