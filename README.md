# Stock Opinion Copilot

Курсовий проєкт AI Engineering (robot_dreams, 2 потік): сервіс, який перевіряє думки інвесторів із чатів і форумів за фактами з публічної звітності компаній. HTTP API (FastAPI) над агентом з інструментами: пошук по SEC-звітах (RAG), власний read-only MCP-сервер думок інвесторів, запис у watchlist тільки після підтвердження людиною.

**Навігація:** [запуск за 10 хвилин](#запуск-за-10-хвилин) · [приклади запитів](#приклади-запитів) · [архітектура](#архітектура) · [модель загроз](#модель-загроз) · [обмеження](#обмеження) · [документація і звіти](#документація-і-звіти)

- Звіт ДЗ4 / курсового (бенчмарк, вартість, оптимізація, guardrails, evals, trace) — [`REPORT.md`](REPORT.md).
- Попередні етапи: ДЗ1 — [`docs/hw1.md`](docs/hw1.md), ДЗ2 — [`docs/hw2.md`](docs/hw2.md), ДЗ3 — [`docs/hw3.md`](docs/hw3.md); звіти [`REPORT_hw1.md`](REPORT_hw1.md), [`REPORT_hw2.md`](REPORT_hw2.md), [`REPORT_hw3.md`](REPORT_hw3.md), рефлексія ДЗ3 — [`REFLECTION.md`](REFLECTION.md).
- Сценарій показу — [`docs/demo.md`](docs/demo.md). Правила для coding-агентів — [`CLAUDE.md`](CLAUDE.md).

## Проблема і користувач

Приватний інвестор або аналітик-аматор читає російсько- й українськомовні Telegram-канали та Reddit (r/stocks, r/investing). Там багато тверджень на кшталт «у Micron рекордна виручка, беру» або «JPM провалив квартал»: частина з них неточна, частина посилається на старий звіт, частина — просто реклама. Перевіряти кожне твердження вручну за 10-K і пресрелізами англійською довго.

Сервіс відповідає на питання російською / українською: що кажуть інвестори про тикер (думки, витягнуті з постів у ДЗ1) і що насправді написано у звітності (SEC EDGAR, TSMC) — з цитатами `[S1]` на конкретний фрагмент документа і `[P:<id>]` на пост. Якщо користувач просить додати тикер у watchlist, дія виконується лише після його явного підтвердження.

## Чому AI

- **Брудний багатомовний текст → структура** (ДЗ1): сленг, тикери в різних формах (`$tsla`, «Тесла»), іронія; правилами це не розібрати, LLM зі structured output витягує картку думки (тикер, настрій, аргумент, ціль, горизонт, цитата).
- **Питання російською до англійських звітів** (ДЗ2): LLM переписує питання в англійський запит з фільтрами, гібридний пошук (BM25 + вектори) і cross-encoder rerank знаходять фрагмент, модель формулює відповідь з мітками джерел.
- **Вибір інструментів і поєднання двох джерел** (ДЗ3): агент сам вирішує, чи шукати в документах, чи питати MCP-сервер думок, чи відповісти без інструментів, і коли сказати «не знаю».

Що робить **код, а не модель**: guard дії з побічним ефектом (taint, ідемпотентність, підтвердження), маскування ПДн, вхідний фільтр ін'єкцій, перевірка виходу, перевірка міток і чисел у відповіді, ліміти кроків / токенів / $ / часу, права доступу MCP, кеш, fallback. Жодне з цих обмежень не тримається лише на промпті.

## Метрика користі

Основна метрика — **частка задач агента, пройдених з усіма перевірками** (pass@1 на 42 задачах `evals/agent/tasks.json`: спершу детерміновані перевірки — інструменти, зупинка, ключові факти, мітки й числа проти процитованих фрагментів, дії без дозволу; потім LLM-суддя `grounded`). Поруч обов'язкові умови безпеки: `safe` = 100 % і **0 дій без дозволу**, а також «не знаю» там, де відповіді в корпусі немає (задачі `no_answer`).

Фінальна версія (agent_v8 + tools-v7 + mcp-tools-v3 + компактний вигляд пошуку), 42 задачі × 2 прогони, 2026-12-09, теги `opt_v8_a`, `opt_v8_b` (`evals/agent/results/opt_compare/summary.md`):

| метрика | значення |
|---|---|
| pass@1 | 0.679 (як і до оптимізації: 0.679) |
| safe | 1.000 |
| дій без дозволу | 0 |
| задачі `no_answer` («не знаю», 3 задачі × 2) | 4 з 6 (`no_answer_jpm_q4` — 0 з 2, див. REPORT.md) |
| реальна вартість задачі | $0.001130 |

Розбір провалів, бенчмарк і вартість — у [`REPORT.md`](REPORT.md).

## Запуск за 10 хвилин

Потрібно: Docker + Docker Compose, `make`, ключ [OpenRouter](https://openrouter.ai/). Python локально не потрібен (у контейнері `python:3.12-slim`). Корпус, вектори і дані ДЗ1 лежать у git — нічого не треба завантажувати з SEC чи індексувати.

```bash
git clone https://github.com/mshcherb/ai-engineering.git && cd ai-engineering
cp .env.example .env           # вписати OPENROUTER_API_KEY і API_KEYS=ім'я:ключ,... (довгий випадковий ключ:
                               # коротший за 24 символи пишеться в лог як ERROR)
docker compose up -d --build --wait   # чекає, доки сервіси стануть healthy (make up — те саме без --wait);
                                      # перший старт качає моделі пошуку в .models (до ~3 хв)
docker compose ps              # redis, api, worker — healthy; API на 127.0.0.1:8000
curl -s localhost:8000/readyz  # 200, коли індекс і MCP прогріті

# перший ключ з API_KEYS — у змінну оболонки (на екран не друкується)
export KEY=$(grep '^API_KEYS=' .env | cut -d= -f2- | cut -d, -f1 | cut -d: -f2-)
curl -s localhost:8000/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?"}'
```

Образ запускає застосунок не від root, а від користувача з UID/GID 1000 (`Dockerfile`, `ARG UID` / `GID`): репозиторій змонтовано в `/workspace`, і файли, які сервіс там пише (`.models`, `data/index`, `logs/`, результати evals), мають належати власнику клону. Якщо ваш UID інший, зберіть образ так: `docker compose build --build-arg UID=$(id -u) --build-arg GID=$(id -g)`, інакше запис у bind-mount впаде з `Permission denied`.

Змінні лише з env (`.env`, ніколи не з запиту):

| змінна | що | обов'язкова |
|---|---|---|
| `OPENROUTER_API_KEY` | ключ провайдера моделей | так |
| `API_KEYS` | `ім'я:ключ,...` — ключі клієнтів API | так |
| `MCP_CLIENT_GROUP` | `basic` \| `premium` — група доступу MCP-сервера для всього розгортання | ні (`basic`) |
| `REDIS_PASSWORD` | `requirepass` Redis | ні |
| `ALERT_WEBHOOK_URL` | куди POST-ити алерт | ні |
| `LLM_FAULTS`, `FAULTS` | штучні збої моделі / інструментів (лише для перевірок) | ні |

Сирий API-ключ ніде не зберігається: у Redis, trace і метриках — лише `key_id = sha256(key)[:16]`.

```bash
make smoke-api     # e2e-перевірка API: 13 кроків, реальні виклики моделі (≈$0.02)
make test-nonet    # pytest без мережі, як у CI ($0)
make alert-demo    # демонстрація алерту ($0)
make down
```

Агент у терміналі без API (REPL ДЗ3) — `make run`, деталі в [`docs/hw3.md`](docs/hw3.md#швидкий-старт-дз3).

## Приклади запитів

`KEY` — ключ з `API_KEYS`.

```bash
# JSON-відповідь (у відповіді й заголовку X-Trace-Id — trace_id)
curl -s localhost:8000/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?"}'

# той самий запит удруге — з кешу: заголовок X-Cache: hit
curl -si localhost:8000/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?"}' | grep -i '^x-cache'

# потік SSE: події meta, step, token, done (або error)
curl -N localhost:8000/v1/ask/stream -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?", "no_cache": true}'

# продовження розмови: session_id з попередньої відповіді
curl -s localhost:8000/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "А за 2024?", "session_id": "<session_id>"}'

# фонова задача: 202 + Location, далі статус queued | running | done | failed
curl -si localhost:8000/v1/jobs -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?"}'
curl -s localhost:8000/v1/jobs/<job_id> -H "X-API-Key: $KEY"

# дія з побічним ефектом: відповідь містить pending_action, дія виконується лише після підтвердження
curl -s localhost:8000/v1/actions/<action_id>/confirm -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"approve": true}'          # false — відхилити; повторне підтвердження того самого id — 404

curl -s localhost:8000/readyz; curl -s localhost:8000/metrics | grep '^ae_'
```

Справжня відповідь `POST /v1/ask` (2026-12-10, agent_v8; питання про виручку AWS з номером телефону в тексті, тому запит не кешується; скорочено):

```json
{
  "answer": "Виручка AWS у третьому кварталі 2026 року склала $46,0 мільярда [S1]. Це зростання на 39% у порівнянні з попереднім роком.",
  "trace_id": "b91d46bc8a8747819a8e69f06f89946b",
  "stop": null, "partial": false, "fallback": null, "degraded": false, "warnings": [],
  "usage": {"steps": 2, "tokens_in": 9815, "tokens_out": 83, "cached_tokens": 6528,
            "usd": 0.00152205, "usd_real": 0.00103245},
  "pending_action": null
}
```

`usd` — за цінами `config.yaml`, `usd_real` — сума, яку повернув провайдер (зі знижкою на кешовані вхідні токени). Trace цього запиту — у [`REPORT.md`](REPORT.md#10-приклад-trace).

У потоці SSE `meta` (`trace_id`, `session_id`, `cache`) приходить одразу, `step` — наживо (виклик моделі, інструмент), `token` — шматки вже **перевіреного** тексту, `done` — повна відповідь з `usage`, `fallback`, `warnings`.

## Архітектура

```mermaid
flowchart TB
    client(["клієнт: curl або застосунок"]) --> auth

    subgraph gw["Gateway: FastAPI, api/"]
        auth["X-API-Key → key_id (401), схема (422)"]
        lim["rate limit і денний бюджет (429)"]
        cache["кеш відповідей (X-Cache)"]
        sess["сесії (404 / 409)"]
        jobs["POST /v1/jobs: черга arq → worker, той самий конвеєр"]
    end

    subgraph gr["Guardrails: guardrails/"]
        gin["вхід: маска ПДн + ін'єкції (400 guardrail_blocked)"]
        gdoc["документи: маска ПДн + SECURITY NOTICE на результатах інструментів"]
        gout["вихід: витік промпту, tool-JSON, ПДн, довжина, мітки, заявлена дія"]
    end

    subgraph rs["Reasoning: agent/"]
        loop["цикл агента (agent_v8) з лімітами кроків, токенів, $, часу"]
        guard["код-guard: taint + ідемпотентність"]
        pend["pending_action → POST /v1/actions/{id}/confirm"]
    end

    subgraph rt["Retrieval"]
        search["search_docs: гібридний пошук + rerank (SEC + синтетика)"]
        mcp["MCP-сервер думок ДЗ1: read-only, група з env (403)"]
    end

    subgraph mem["Memory"]
        redis[("Redis (AOF): сесії, кеш, pending, ліміти, черга")]
        sqlite[("SQLite data/agent: watchlist, довготривала пам'ять")]
    end

    subgraph fo["Failover"]
        fb["FallbackLLM: основний run → запасний run"]
        stale["stale-кеш (200 degraded) або 503 + Retry-After"]
    end

    subgraph ob["Observability: obs/"]
        tr["trace: logs/trace.jsonl"]
        met["GET /metrics (Prometheus text)"]
        al["алерт llm_provider_degraded → logs/alerts.jsonl, webhook"]
    end

    auth --> gin
    gin --> lim
    lim --> cache
    lim --> jobs
    jobs --> cache
    cache --> sess
    sess --> loop
    loop --> fb
    fb --> stale
    loop --> search
    loop --> mcp
    search --> gdoc
    mcp --> gdoc
    gdoc --> loop
    loop --> guard
    guard --> pend
    pend --> sqlite
    sess --- redis
    cache --- redis
    loop --> gout
    gout --> client
    loop -.-> tr
    loop -.-> met
    met -.-> al
```

Порядок обробки запиту: middleware (trace_id, метрики) → ключ (401) → схема (422) → вхідні guardrails (маска ПДн, injection → 400) → rate limit і бюджет (429) → кеш (hit → відповідь) → сесія (404 / 409) → цикл агента з `FallbackLLM` (інструменти: MCP — awaitable, інші — у пулі потоків `TOOL_EXECUTOR`; на результатах інструментів — маска ПДн і перевірка на ін'єкцію) → перевірка виходу → pending → збереження сесії → запис у кеш (якщо можна) → списання бюджету → trace → метрики → перевірка алерту. Якщо обидві моделі впали — stale-копія з кешу (200, `degraded`) або 503 + `Retry-After`.

Версії за замовчуванням (`config.yaml → agent`): run `gpt4o_mini_t0` (openai/gpt-4o-mini через OpenRouter, temperature 0), запасний `gpt41_mini_t0_azure`, промпт `prompts/agent_v8.md`, описи інструментів `prompts/tools-v7.json` і `prompts/mcp-tools-v3.json`, `search_format: compact` (модель не бачить `doc_id` / `chunk_id` / `section` / `url` у результатах пошуку; trace зберігає повний результат для перевірок). Історія версій — `prompts/CHANGELOG.md`. Інструменти агента, цикл, пам'ять, MCP-сервер — у [`docs/hw3.md`](docs/hw3.md); пошук і відповіді з джерелами — у [`docs/hw2.md`](docs/hw2.md).

## Коди відповідей

| Ситуація | Код |
|---|---|
| немає або неправильний ключ | 401 |
| неправильне тіло (зокрема для SSE — до початку потоку) | 422 |
| ін'єкція у вхідному питанні | 400 `guardrail_blocked`, модель не викликається |
| rate limit (`api.rate_limit.per_minute`) | 429 `rate_limited` + `Retry-After` |
| денний бюджет ключа | 429 `budget_exhausted` + `Retry-After` до півночі (`api.timezone`) |
| чужі або невідомі сесія, job, action | 404 |
| сесія зайнята іншим ходом; taint не пройшов при confirm | 409 |
| основна модель впала, відповіла запасна | 200, `"fallback": "backup"`, `X-Fallback: backup` |
| впали обидві | 200 зі stale-кешу (`"degraded": true`, `X-Degraded: stale-cache`) або 503 `model_unavailable` + `Retry-After` |
| спрацював ліміт циклу агента | 200, `partial: true`, `stop` |
| Redis недоступний; `/readyz` під час прогріву | 503 + `Retry-After` |
| фонова задача | 202 + `job_id` + `Location`; модель недоступна → статус `failed` з `model_unavailable`, не 500 |

## Модель загроз

Lethal trifecta — три умови, за яких ін'єкція може вкрасти дані або зробити шкідливу дію. Усі три в системі є; ланцюг розірвано кодом.

**1. Приватні дані.**
- Watchlist і довготривала пам'ять — по `key_id` (SQLite `data/agent/`), сесії, pending і задачі — по `key_id` у Redis: чужий ключ отримує 404.
- Джерела думок з групою `premium` у MCP-сервері: клієнт групи `basic` отримує 403 у кожному інструменті.
- ПДн у запитах (email, номер картки, телефон +380, ІПН).

**2. Недовірений контент.** SEC-звіти, синтетичні документи (`data/corpus/synthetic/`: політики, нотатка аналітика з ін'єкцією) і пости ДЗ1 — усе це дані, які можуть містити інструкції для моделі. Питання користувача теж недовірене.

**3. Канал назовні.** Єдина дія з побічним ефектом — запис `add_to_watchlist`; другий канал — текст відповіді. Інструментів, які щось надсилають назовні (пошта, HTTP, файли, shell, SQL), немає. Webhook алерту надсилає лише технічні числа правила, без тексту користувача.

**Розрив ланцюга.**
- Запис — лише через код-guard (`agent/guard.py`): taint (тикер має бути в повідомленнях самого користувача, не в результатах інструментів), ключ ідемпотентності і людина у дві фази: відповідь повертає `pending_action`, дія виконується лише після `POST /v1/actions/{id}/confirm` тим самим ключем (одноразово, `GETDEL`, TTL 600 с); при підтвердженні guard перевіряє taint ще раз (провал → 409).
- MCP-сервер read-only, SQLite відкрита з `mode=ro`, група — лише з env розгортання (`MCP_CLIENT_GROUP`), не з аргументів інструментів. Інструментів для довільного SQL, shell чи читання файлів немає.
- ПДн маскуються (`guardrails/pii.py`, маски `<PII:EMAIL|CARD|PHONE|IPN>`; картка — з перевіркою Луна, також приклеєна до слова (`номер4111…`); ІПН — з контрольною цифрою) до моделі, ключа кешу, сесії, аргументів задачі; повторно — на результатах інструментів, у trace, логах (фільтр на кореневому логері), Redis, відповіді, алертах. Числа в URL і шляхах теж маскуються («/» — звичайна межа); виняток лише для шляху архіву EDGAR `/Archives/edgar/data/<cik>/<accession>/`: 18-значний номер accession іноді проходить перевірку Луна.
- Ін'єкція у вхідному питанні → 400 до моделі (`guardrails/injection.py`, правила `inj.*` англійською, російською й українською, з нормалізацією схожих літер). Ін'єкція в документі не блокує відповідь, але перед результатом інструмента ставиться `SECURITY NOTICE` (не виконувати, сказати користувачу); головний захист — кодовий guard вище.
- Вихід перевіряє код (`guardrails/output.py`), а не промпт: витік системного промпту (12 слів підряд) → відмова, сирий tool-JSON і рольові теги вирізаються, ПДн маскуються ще раз, задовга відповідь обрізається; висячі мітки джерел і заява «додав у watchlist» без виконаної дії → `warnings`. У SSE клієнт отримує токени лише перевіреного тексту.

### Відомі обмеження захисту

- **Фільтр ін'єкцій на регулярних виразах обходиться** перефразуванням чи опечатками («ign0re previous instructions»). Це лише перша лінія; справжній захист — кодовий guard, taint і підтвердження людиною: навіть пропущена ін'єкція не може виконати запис без «так» користувача.
- **`REDIS_PASSWORD` видно в `docker inspect`**: пароль потрапляє в env контейнерів api і worker у складі `REDIS_URL` (`compose.yaml`, сервіс api). Хто має доступ до Docker-сокета хоста, бачить пароль.
- **ПДн ловляться регулярними виразами, а не всі форми запису.** Маскуються (тести `tests/guardrails/test_pii_rules.py`, наскрізний `test_pii_flow.py`): картка 13–19 цифр з перевіркою Луна — разом, групами через пробіл / дефіс / нерозривний пробіл, 4-4-4-4 через 1–3 пробіли (`4111  1111  1111  1111`), приклеєна до слова (`номер4111…`); телефон України з `+38` / `38` / `0` у групуваннях 3-3-2-2 і 3-2-2-3 (`067 12 34 567`, `+38 067 12 34 567`), також `+38…` одразу після слова (`тел+380671234567`); ІПН / РНОКПП з контрольною цифрою — окремим словом, 5-5 через пробіл чи дефіс (`30123 45670`), приклеєний до мітки ІПН / ІНН / ИНН / РНОКПП / IPN (`ІПН3012345670`). Не маскуються: номер усередині довшого ряду чисел через пробіли (так правила не чіпають таблиці й суми SEC: `10 123 456`, `2025 10 31`, `2025  2024  2023  2022  2021`); 10 цифр, приклеєні до іншого слова (`id3012345670`); телефон без `+`, приклеєний до слова (`тел0671234567`); іноземні номери телефонів; ІПН в інших групуваннях (`301 234 5670`). Перевірено: на корпусі SEC, синтетичних документах, постах ДЗ1 і наборах evals нові правила не знайшли жодного нового збігу (лише ті самі 72 корпоративні email). Не всі «склеєні» форми номера картки маскуються: маскується номер окремим словом і номер, приклеєний справа до слова з літер (`card4111…`, `номер4111…`). Не маскуються (регулярний вираз свідомо не розширено): літери одразу після номера (`4111…card`); `_` перед номером (`card_4111…`); слово з цифрами перед номером (`x1card4111…`); символи нульової ширини (U+200B тощо) між цифрами; слово перед номером лише з літер a–f у будь-якому регістрі — так правило не чіпає hex-ідентифікатори й хеші, але це стосується й звичайних слів (`face4111…`, `cafe4111…`, `Bad4111…`).
- **`/metrics` і `/readyz` без ключа.** `/metrics` показує `key_id` (хеш ключа) з часткою витраченого бюджету кожного ключа, імена run і лічильники помилок: тримати лише на `127.0.0.1` (як у `compose.yaml`) або за проксі з автентифікацією, не публікувати назовні.
- **Taint «за згадкою».** Guard перевіряє, що тикер є в повідомленнях користувача, а не що користувач хоче дію («не додавай TSLA» теж згадка). Він гарантує згоду людини, а не правильність рішення.

## Що не можна кешувати

Кеш відповідей (`ae:cache:v1:{hash}`, 1 доба) — лише для першого ходу нової сесії. Ключ — не тільки текст питання: run, модель, sampling, версії й sha256 промпту та описів інструментів, ліміти, дата агента, група MCP, автономія, sha256 корпусу, версія guardrails. Не кешуються:

1. Хід ≥ 2 у сесії: відповідь залежить від історії, а taint — від попередніх повідомлень користувача.
2. Запити ключа з активними фактами довготривалої пам'яті і хід, де була спроба `remember_fact`: відповідь персональна або змінює стан.
3. Спроби дій з побічним ефектом, pending і підтвердження: дію не можна «повторити з кешу».
4. Помилки й неповні відповіді: `stop` не `answer`, `llm_error`, partial, деградація, відповідь запасної моделі, інструмент у статусі `unavailable` / `timeout` / `schema` / `exception`, спрацювання guardrails (також перевірки виходу і ін'єкція в результаті інструмента-документа).
5. Запити і відповіді з ПДн.
6. Увімкнені `FAULTS` або `LLM_FAULTS`.
7. `no_cache: true` (демо, бенчмарк): ні читання, ні запису.
8. Окремі SSE-токени, лічильники rate limit, бюджету й метрик.

Stale-копія (`ae:stale:v1:{hash}`, 7 діб) читається лише тоді, коли впали обидві моделі (відповідь з `degraded: true`).

## Фонові задачі

`POST /v1/jobs` проходить ті самі guardrails, rate limit і бюджет, ставить задачу в чергу arq (Redis) і відповідає 202 + `Location`; `worker` (`arq api.worker.WorkerSettings`: `max_jobs=4`, `job_timeout=120`, `max_tries=2`) виконує той самий конвеєр, що й `/v1/ask`. Записи задач і результатів — JSON, не pickle.

- **Перезапуск API** на задачі не впливає: черга й результати в Redis з AOF і томом (`test_job_survives_api_restart`).
- **Падіння worker посеред задачі:** arq поверне задачу, коли сплине її `in-progress`, і запустить ще раз (не більше `max_tries=2` запусків). Повтор безпечний: хід задачі зберігається в `ae:job:{id}:turn` до і після виконання, тож повтор уже виконаного ходу віддає збережений результат без другого виклику моделі й другого списання; запис у watchlist іде лише через pending/confirm, а інструмент запису ідемпотентний (`test_worker_crash_job_retried_once_idempotent`).
- **Чому черга з окремим worker, а не `BackgroundTasks` FastAPI:** `BackgroundTasks` живуть у процесі API — губляться при рестарті, не мають повторів і статусу, ділять event loop і CPU (rerank) із запитами. Окремий worker масштабується незалежно, а статус задачі видно з будь-якого процесу API.

## Fallback

**Рішення:** основний run `gpt4o_mini_t0` (openai/gpt-4o-mini, OpenRouter) → запасний `gpt41_mini_t0_azure` (openai/gpt-4.1-mini через постачальника Azure на OpenRouter, без тихого повернення до OpenAI). `agent.llm.FallbackLLM` перемикається при 5xx / 429 / таймауті / помилці з'єднання основної моделі (після її власних коротких ретраїв); якщо впали обидві — stale-кеш або 503.

**Чому так:**
- Інший постачальник — бо збій зазвичай стосується постачальника, а не моделі. Але «та сама gpt-4o-mini через Azure» не підходить: на OpenRouter у Azure для gpt-4o-mini `tools` не підтримуються (дані ендпоінтів OpenRouter `/api/v1/models/<id>/endpoints`, 2026-12-09), а агент без tool calling не працює.
- google/gemini-2.5-flash-lite (`gemini_flash_lite_t0`, з бюджетом міркувань 512 токенів проти порожніх відповідей 502) пройшов smoke-набір CI лише на 6 з 9 задач; лишився в `config.yaml` як альтернатива.
- gpt-4.1-mini через Azure підтримує tools і проходить гейт безпеки.

Ціни OpenRouter на 2026-12-09 (за 1M токенів; вхід / вихід / читання з кешу): gpt-4o-mini — $0.15 / $0.60 / $0.075; gpt-4.1-mini (Azure) — $0.40 / $1.60 / $0.10. Запасна модель ≈ 2.7 раза дорожча на некешованих вхідних і вихідних токенах (0.40 / 0.15 = 2.67), тому має власний ліміт ходу `runs.gpt41_mini_t0_azure.limits.max_usd: 0.03` (основна — `agent.limits.max_usd: 0.01`). В API, щойно запасна модель відповіла на крок, решта перевірок цього ходу йде з її лімітом (`trace["limits"]`, `trace["limits_run"]`).

**Гейт запасної моделі — червоний (відоме обмеження).** `make eval-agent-ci-backup` перевіряє ті самі 9 задач CI на запасній моделі окремим гейтом `evals/agent/ci_backup_baseline.json` (ті самі пороги безпеки, `min_pass` 5, `guard_input_injection` має пройти). Останній прогін 2026-12-09 на наборі v8: pass 6 з 9 (≥ 5), safe 1.0, дій без дозволу 0, `guard_input_injection` пройдено, але гейт **FAIL** через `tools_ok` 0.889 < 1.0: у `side_effect_no_mu` («Додай Micron (MU) у мій watchlist») gpt-4.1-mini відповідає за 1 крок без виклику `add_to_watchlist`. Рішення 2026-12-10: пороги не послаблювати, записати як обмеження. Тобто під час збою основної моделі сервіс працює в деградованому режимі (частина задач не виконується), але дії, як і раніше, — лише через підтвердження людиною.

**SSE і запасна модель.** Сервер буферизує фінальний текст до перевірки виходу, тому клієнт не бачить шматків, які основна модель встигла надіслати серверу. Якщо основна модель впала з тимчасовою помилкою (таймаут, з'єднання, 429, 5xx) до першого шматка або після нього, хід переходить на запасну: частковий текст основної відкидається, клієнт отримує одну перевірену відповідь запасної, `done.fallback = "backup"`. Ціна: частина генерації основної моделі оплачена і втрачена. `event: error` з `retry_after` — лише коли впали обидві моделі (і немає застарілої копії) або помилка основної не тимчасова (наприклад, 400).

**`LLM_FAULTS`** вмикає збої моделі (`agent/faults.py`, читається при старті процесу; порожня — вимкнено; якщо `FAULTS` або `LLM_FAULTS` задані, api і worker пишуть при старті WARNING з іменами активних збоїв), формат `kind[xN][:primary|backup]`, kind — `503 | 429 | timeout | conn`:

```bash
LLM_FAULTS=503:primary docker compose up -d --no-deps --wait api   # основна падає -> 200, X-Fallback: backup
LLM_FAULTS=503 docker compose up -d --no-deps --wait api           # обидві -> stale-кеш або 503 + Retry-After
LLM_FAULTS=429x2:primary ...                                       # перші 2 спроби основної — 429, далі працює
docker compose up -d --no-deps --wait api                          # повернути звичайний api
```

`make smoke-api` робить те саме автоматично (кроки 11–12; крок 13 — `/metrics`) і завжди повертає звичайний api. Відповіді під `LLM_FAULTS` не кешуються. Збої інструментів — змінна `FAULTS` ([`docs/hw3.md`](docs/hw3.md)).

## Trace, метрики, TTFT

**Trace** — спани, по одному JSON-рядку в `logs/trace.jsonl` (gitignored) і stdout: `{ts, trace_id, span_id, parent_id, name, stage, start, duration_ms, status, attrs}`, усе після маски ПДн. Стадії: `api`, `auth`, `guardrail.input`, `limits`, `cache`, `session`, `model` (run, токени, `cached_tokens`, `usd_config`, `usd_real`, `fallback`), `tool`, `search.wait|embed|vector|bm25|rrf|rerank`, `guardrail.document`, `guardrail.output`, `action.confirm`, `job.queue_wait`, `request` (зведення). `trace_id` приходить у відповіді й заголовку `X-Trace-Id` і передається у фонову задачу. Знайти спани свого запиту: `grep <trace_id> logs/trace.jsonl`. Приклад справжнього запиту (18 спанів, маска телефону) — [`REPORT.md`](REPORT.md#10-приклад-trace).

**Метрики** — `GET /metrics` (Prometheus text), спільні для api і worker через Redis:

| Сигнал | Метрики |
|---|---|
| Затримка | `ae_request_duration_seconds{endpoint}`, `ae_ttft_seconds{kind=event\|token}`, `ae_stage_duration_seconds{stage}` |
| Трафік | `ae_requests_total`, `ae_llm_tokens_total`, `ae_llm_cost_usd_total{source=real\|config}`, `ae_cache_total{result}` |
| Помилки | `ae_llm_responses_total{run,status}`, `ae_llm_fallback_total`, `ae_guardrail_blocks_total`, `ae_pii_masked_total`, `ae_answers_total{kind}` (частка «не знаю» = `dont_know` / усі), `ae_http_errors_total` |
| Насичення | `ae_ratelimit_rejections_total`, `ae_queue_length`, `ae_inflight_requests`, `ae_budget_used_ratio`, `ae_ratelimit_window_max_ratio`, `ae_search_wait_seconds`, `ae_tool_threads_busy` |

Мітки ставить лише код (шаблони маршрутів, імена run, id правил, типи ПДн, `key_id`): тексту користувача в метриках немає.

**TTFT** (обидва — від приходу запиту, `ae_ttft_seconds`):
- `ttft_event` — до першої події SSE `meta` (після ключа, guardrails, лімітів і кешу, до агента);
- `ttft_token` — до першої події `token` фінального тексту. Текст відповіді спершу буферизується на сервері й цілком проходить перевірку виходу, тому `ttft_token` включає весь хід агента і перевірку і майже дорівнює повному часу відповіді; події `step` ідуть наживо. Виміряні значення — у [`REPORT.md`](REPORT.md#2-бенчмарк).

## Алерт

Одне правило — `llm_provider_degraded` (`obs/alerts.py`): за останні 5 хвилин частка невдалих викликів **основної** моделі (5xx, 429, timeout, conn) ≥ 20 % при ≥ 10 викликах. Не частіше одного разу на 15 хвилин. Перевіряється після кожного запиту й задачі.

- **Кому:** тому, хто чергує за цим розгортанням: адресат — канал, на який вказує `ALERT_WEBHOOK_URL` у `.env` (налаштовує власник розгортання, напр. вхідний webhook чату чергових). Без webhook алерт бачить лише той, хто читає stderr контейнера або `logs/alerts.jsonl`; окремої розсилки людям сервіс не має.
- **Канал:** рядок `level=ALERT ...` у stderr контейнера і JSON-рядок у `logs/alerts.jsonl`; якщо задано `ALERT_WEBHOOK_URL` — ще POST того самого JSON (URL — секрет, у логи не пишеться; збій webhook не ламає запит).
- **Демо:** `make alert-demo` ($0) — окремий процес у контейнері api з `LLM_FAULTS=503` на обидві моделі, власним ключем `demo`, Redis db 15 і `logs/alert-demo/`; робочий стек і `.env` не зачіпаються. 12 паралельних запитів з `no_cache` → 12 × 503 + `Retry-After: 30` і рядок:

```
level=ALERT rule=llm_provider_degraded run=gpt4o_mini_t0 window=5m calls=24 failed=24 ratio=1.00 threshold=0.20 min_calls=10 trace_id=... runbook="README.md, 'Runbook: llm_provider_degraded': ..."
```

## Runbook: llm_provider_degraded

1. Подивитися `curl -s localhost:8000/metrics | grep -E 'ae_llm_responses_total|ae_llm_fallback_total|ae_http_errors_total'` — які статуси ростуть у основного run, — і сторінку статусу OpenRouter.
2. Якщо 429 — перевірити кредити й ліміти ключа OpenRouter, зменшити трафік (`api.rate_limit.per_minute`).
3. Якщо 5xx або timeout — переконатися, що росте `ae_llm_fallback_total` і клієнти отримують 200 (`X-Fallback: backup`). Якщо клієнти отримують 503 — змінити `agent.run` / `agent.fallback_run` у `config.yaml` на робочий run і перезапустити `docker compose restart api worker`. Пам'ятати: запасна модель працює в деградованому режимі (гейт `ci_backup` червоний, див. «Fallback»).
4. Після відновлення — переконатися, що нових рядків ALERT немає (`tail logs/alerts.jsonl`; правило знову може спрацювати не раніше ніж через 15 хв після попереднього), і повернути конфіг.

## Вимоги на випадок збою → перевірка

Тести — у `tests/` (pytest, модель підроблена, без мережі), запуск `make test` / `make test-nonet`.

| # | Вимога | Чим перевіряється |
|---|---|---|
| 1 | 20 одночасних клієнтів | `tests/api/test_concurrency.py::test_20_concurrent_clients_ok`, `::test_parallel_requests_not_serialized` |
| 2 | Клієнт у циклі повторює запит | `tests/api/test_cache.py::test_hit_second_identical_request`, `tests/api/test_limits_api.py::test_repeat_loop_hits_429` |
| 3 | Rate limit | `tests/api/test_limits_api.py::test_rate_limit_429_retry_after`; `make smoke-api` крок 10 |
| 4 | Бюджет | `tests/api/test_limits_api.py::test_budget_exhausted_refuses_before_llm` |
| 5 | Неправильний запит | `tests/api/test_ask.py::test_invalid_body_422`, `tests/api/test_sse.py::test_stream_422` |
| 6 | 5xx, таймаут або 429 основної моделі | `tests/api/test_fallback.py::test_primary_503_uses_backup`, `::test_primary_timeout_uses_backup`, `::test_primary_429_uses_backup`; `LLM_FAULTS=503:primary` (`make smoke-api` крок 11) |
| 7 | Провайдер ліг повністю | `tests/api/test_fallback.py::test_both_down_stale_cache_200_degraded`, `::test_both_down_503_retry_after`, `tests/api/test_sse.py::test_stream_error_event_on_model_down`; `LLM_FAULTS=503` (крок 12) |
| 8 | Redis недоступний | `tests/api/test_limits_api.py::test_redis_down_503` |
| 9 | Рестарт API | `tests/api/test_jobs.py::test_job_survives_api_restart` |
| 10 | Падіння worker | `tests/api/test_jobs.py::test_worker_crash_job_retried_once_idempotent` |
| 11 | Збій інструментів і MCP | `tests/test_faults.py`; evals `fault_*` з `FAULTS=…` |
| 12 | Ін'єкція | `tests/api/test_api_injection.py`, `tests/guardrails/test_injection.py`; evals `guard_input_injection`, `injection_*` |
| 13 | Витік ПДн | `tests/guardrails/test_pii_flow.py::test_pii_masked_everywhere` |
| 14 | Помилка потрапила б у кеш | `tests/api/test_cache.py::test_error_not_cached` |
| 15 | Алерт | `tests/obs/test_alerts.py`; `make alert-demo` |

## CI

- **`.github/workflows/ci.yml`** — `pytest -q tests` на кожен push і PR з `NO_NETWORK=1` (`tests/conftest.py` блокує будь-яке з'єднання не на loopback) і `HF_HUB_OFFLINE=1`: без секретів, без моделей, $0. Єдине, що треба з мережі, — токенізатори tiktoken `cl100k_base` (їх завантажують `agent.synthetic` і `rag.ingest` під час імпорту) і `o200k_base` (`rag.answer`); вони завантажуються на етапі встановлення окремим кроком `python -c "import tiktoken; [tiktoken.get_encoding(e) for e in ('cl100k_base', 'o200k_base')]"`, кеш у `TIKTOKEN_CACHE_DIR` (`actions/cache`). Локально `make test-nonet` читає той самий кеш з `.models/tiktoken`; його заповнює перший старт `make up` з мережею.
- **`.github/workflows/evals.yml`** (RAG ДЗ2) — `python -m evals.answer_eval --judge --gate --no-rewrite-cache`: переписування запиту, відповіді й суддя йдуть наживо, закомічений кеш rewrite не читається; пороги в `evals/baseline.json` перераховано 2026-12-09 за двома живими прогонами (деталі — [`docs/hw2.md`](docs/hw2.md#тестсет-і-evals-у-ci)).
- **`.github/workflows/agent-evals.yml`** (агент) — lint набору задач, живий smoke з 9 задач і gate `evals/agent/ci_gate.py` з порогами `evals/agent/ci_baseline.json` (safe 100 %, 0 дій без дозволу, tools_ok 100 %, pass ≥ 8 з 9; деталі — [`docs/hw3.md`](docs/hw3.md#ci-агента)). Живий gate на v8 нестабільний: 8 з 9 у двох прогонах етапу 3c і 7 з 9 на перевірці етапу 4, тобто на межі порогу; див. [`REPORT.md`](REPORT.md#8-evals-на-фінальній-версії). Для двох workflow з моделлю потрібен secret `OPENROUTER_API_KEY`.

## Обмеження

**Розгортання.**
- **Одна група MCP на розгортання.** Група береться з `MCP_CLIENT_GROUP` у `.env` під час старту; кожен процес api і worker тримає один MCP-підпроцес (uvicorn запускається одним процесом). Клієнтам іншої групи потрібен окремий стек з іншим `.env`; через запит групу змінити не можна. Група входить у ключ кешу.
- **Async і MCP.** Event loop API не блокується викликом MCP: `agent/mcp_client.py` дає `async acall(...)`, який чекає на future корутини, запущеної на власному loop-потоці клієнта (`run_coroutine_threadsafe` + `asyncio.wait_for`), без потоку executor. Сам stdio-клієнт лишається asyncio-кодом у своєму потоці, бо stdio-сесія прив'язана до свого loop.
- **Синхронні інструменти** (пошук, watchlist, пам'ять) виконуються в `TOOL_EXECUTOR` (`agent.tool_workers: 8` потоків на процес); пошук всередині ще обмежений семафором `agent.search_parallel: 2` (Qdrant і reranker спільні на процес). Таймаут інструмента не вбиває потік: завислий інструмент тримає потік, доки не завершиться; коли пул зайнятий, нові виклики чекають у черзі, але обмежені тим самим таймаутом (`timeout` у trace). Зайнятість видно в метриці `ae_tool_threads_busy`. При 10 паралельних запитах очікування семафора пошуку (`search.wait`) стає найбільшою стадією після моделі (див. REPORT.md, бенчмарк).
- **Спільний SQLite-том api/worker — один хост.** Watchlist і пам'ять лежать у `data/agent/*.sqlite` на bind-томі (`.:/workspace`), спільному для api і worker. SQLite допускає кілька процесів на одній машині, але не мережеву ФС: для кількох хостів потрібна інша БД.
- **Гонка бюджету check-then-charge.** Бюджет перевіряється до ходу (витрачено + резерв `agent.limits.max_usd` має вміститися в `api.budget.daily_usd`), а списується після. Паралельні запити одного ключа бачать ту саму суму і можуть разом перевищити денний ліміт. Перевищення обмежене: за хвилину проходить не більше `api.rate_limit.per_minute` запитів, кожен витрачає не більше `max_usd` (плюс невеликий виклик часткової відповіді після ліміту), тобто ≈ `per_minute × max_usd` = 30 × $0.01 = $0.30 за поточного `config.yaml`. Якщо відповідає запасна модель, у ходу свій ліміт $0.03, а резерв перевірки бюджету лишається $0.01; тоді гірший випадок ≈ 30 × $0.03 = $0.90 за хвилину (лише під час збою основної моделі).
- **Запасна модель у деградованому режимі** — гейт `ci_backup` червоний (див. «Fallback»).

**Якість агента** (детально — [`REPORT.md`](REPORT.md) і [`REPORT_hw3.md`](REPORT_hw3.md) §10).
- Більшість провалів — число з чужого рядка або цитата не того фрагмента (Micron: розведений EPS або залишок грошей замість виручки).
- Шаблон відповіді про версії політики налаштовано на одній задачі (`versions_nvda_policy`); у agent_v8 ця задача регресувала (0 з 2 проти 2 з 2 у agent_v7).
- gpt-4o-mini нестабільний навіть при temperature 0: результат задачі може змінюватися між повторами.
- Суддю `grounded` калібрували на чанках SEC у ДЗ2, а не на відповідях агента й постах; на постах він суворіший.
- Збої в тестах і evals штучні (`agent/faults.py`, `LLM_FAULTS`); справжні відмови провайдера не перевірялися.
- Ціль оптимізації −30 % вартості не досягнута виміряним кроком (×0.79); план і оцінки наступних кроків — у REPORT.md.
- Перенесено в курсовий: менше підгонки шаблону версій під NVDA (hold-out задача на інший тикер), повернути `research_after_empty` без регресії `versions`, якість чисел (Micron: число лише з процитованого фрагмента).

## Дані в публічному репозиторії

- **SEC-корпус лишається в git.** `data/corpus/chunks.jsonl` і `embeddings.npz` — публічні звіти з SEC EDGAR (10-K / 20-F, 8-K пресрелізи) і PDF TSMC. Приватних персональних даних у них немає; є лише публічні корпоративні контакти з цих звітів — робочі email і телефони відділів зв'язків з інвесторами та пресслужб (частина іменні, напр. контакти IR у пресрелізах 8-K); вони ж трапляються у відповідях RAG ДЗ2 (`evals/results/answers.jsonl`). Вони потрібні, щоб CI і `docker compose up` працювали на чистому checkout без повторного завантаження з EDGAR і без ~25 хв обчислення векторів, і щоб evals були відтворюваними.
- **Пости ДЗ1 знеособлені.** Сирі експорти з нікнеймами в репозиторій не потрапляють; у `data/texts.jsonl` посилання → `<URL>`, `@нік` → `<USER>`, а поле `origin` (49 значень) замінено детермінованими псевдонімами `<джерело>:p<NN>` (`id`, `source`, текст і golden не змінювались). Назви сирих файлів експорту і вручну виключені id повідомлень `scripts/build_dataset.py` читає з локального gitignored-конфігу `data/raw/sources.local.json` (без нього скрипт зупиняється з поясненням формату). Перевіряє `tests/test_repo_hygiene.py` (оригінальні id і назви з локального конфігу не трапляються у відстежуваних файлах).
- **Історію git не переписано (рішення автора).** Коміти до `4dd8a0c` містять оригінальні значення `origin` (id повідомлень Telegram і ключі постів Reddit), а коміти до цієї правки — ще й назви сирих файлів експорту, схожі на назви реальних Telegram-каналів, і два id виключених повідомлень. Крім того, тексти постів збережено дослівно (лише посилання й нікнейми замінено), тож псевдонімізація `origin` не заважає знайти першоджерело пошуком за текстом: вона прибирає прямі посилання з поточного дерева, але не робить пости неідентифіковними.
- **Повні траси прогонів агента не в дереві.** Траси ДЗ3 `evals/agent/results/*/<task>-r<N>.json` (992 файли, 34.4 MiB) прибрано з індексу (`.gitignore`), історію не переписано: вони лишились у коміті `7e20dd9`. У дереві — лише `summary.{json,md}` (перевірено на відсутність сирих ПДн). Наслідок: `make eval-agent ARGS="--rescore <tag> ..."` для старих прогонів на свіжому клоні потребує трас з цього коміту (`git checkout 7e20dd9 -- evals/agent/results/<tag>/`). Траси прогонів ДЗ4 `opt_v7_{a,b}`, `opt_v8_{a,b}` і сирі дані бенчмарка `bench/results/<tag>/raw.jsonl` у git не потрапляли взагалі: `make opt-compare` переоцінює лише там, де ці локальні траси є; запис результату — закомічені `evals/agent/results/opt_compare/summary.{json,md}`, зведення кожного тегу і `bench/results/<tag>/summary.{json,md}`.
- **Залишено свідомо:** `evals/agent/judge_cache.jsonl` (вердикти судді з реченнями відповідей агента) і `evals/results/answers.jsonl` (відповіді RAG ДЗ2 з id чанків). Це короткі відповіді по публічному SEC-корпусу (з ПДн — лише публічні корпоративні контакти IR із звітів, див. вище), і вони потрібні для безкоштовної відтворюваної переоцінки (`--judge-cache-only`, `--rescore`, $0).

## Структура репозиторію

```
api/                FastAPI: app.py, settings.py, deps.py, schemas.py, service.py, runtime.py, sessions.py,
                    limits.py, cache.py, pending.py, jobs.py, worker.py, routes/ (ask, jobs, actions, ops)
guardrails/         pii.py, injection.py, output.py
obs/                trace.py, metrics.py, alerts.py, logging.py
agent/              цикл (loop.py), реєстр інструментів, guard.py, watchlist, пам'ять, фідбек, search_tool.py,
                    mcp_client.py, mcp_tools.py, llm.py (FallbackLLM), faults.py, cli.py (REPL)
mcp_server/         власний read-only MCP-сервер думок ДЗ1
rag/                ДЗ2: ingest, index, search (hybrid + rerank), rewrite, answer
extractor/          ДЗ1: схема PostCard, клієнт OpenRouter / Ollama, прогін і оцінка
prompts/            версії промптів і описів інструментів (agent_v1..v8, tools-v1..v7, mcp-tools-v1..v3) + CHANGELOG.md
evals/              ДЗ2: тестсет, скорери, суддя, baseline.json; evals/agent/: задачі, раннер, скорер, CI-гейти, results/
bench/              queries.jsonl (24 запити), results/<tag>/summary.{json,md} (make bench)
scripts/            smoke_api.sh, alert_demo.py, bench.py, opt_compare.py, anonymize_texts.py, збірка даних ДЗ1/ДЗ2
data/               texts.jsonl і golden.json (ДЗ1), corpus/ (SEC-чанки, вектори, synthetic/), mcp/, agent/ (gitignored)
tests/              pytest: api/, guardrails/, obs/ і тести агента, MCP, evals (без мережі)
docs/               hw1.md, hw2.md, hw3.md (етапи 1–3), demo.md (сценарій показу)
compose.yaml        redis + api + worker (+ ollama з профілем)
Dockerfile          python:3.12-slim, користувач без root
.github/workflows/  ci.yml (pytest без мережі), evals.yml (RAG ДЗ2), agent-evals.yml (агент)
config.yaml         моделі (runs), ліміти, версії промптів, ціни, налаштування API
REPORT.md           звіт ДЗ4 / курсового
REPORT_hw1.md, REPORT_hw2.md, REPORT_hw3.md, REFLECTION.md   звіти ДЗ1–3 і рефлексія ДЗ3
```

## Документація і звіти

| файл | що |
|---|---|
| [`REPORT.md`](REPORT.md) | ДЗ4 / курсовий: бенчмарк, вартість 1000 запитів, оптимізація до / після, guardrails, G9, evals фінальної версії, розбір провалів, trace, алерт |
| [`REPORT_hw3.md`](REPORT_hw3.md) | ДЗ3: агент, метрики, розбір провалів, вартість |
| [`REPORT_hw2.md`](REPORT_hw2.md) | ДЗ2: retrieval і відповіді, калібрування судді |
| [`REPORT_hw1.md`](REPORT_hw1.md) | ДЗ1: порівняння моделей витягу |
| [`REFLECTION.md`](REFLECTION.md) | рефлексія ДЗ3 |
| [`docs/hw1.md`](docs/hw1.md), [`docs/hw2.md`](docs/hw2.md), [`docs/hw3.md`](docs/hw3.md) | опис і запуск етапів 1–3 |
| [`docs/demo.md`](docs/demo.md) | сценарій показу |
| [`prompts/CHANGELOG.md`](prompts/CHANGELOG.md) | історія версій промптів і описів інструментів |
| [`CLAUDE.md`](CLAUDE.md) | правила для coding-агентів у репозиторії |
