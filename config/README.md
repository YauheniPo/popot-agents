# Настройки локального проекта

Секреты хранятся в корневом `.env`, примеры переменных — в `.env.example`.
В JSON записываются настройки и имена переменных окружения, без значений ключей.

| Файл | Что менять |
| --- | --- |
| [monitoring.json](monitoring.json) | Настройки Grafana/Prometheus и секции `resources` для Grafana, Prometheus, kube-state-metrics и OTEL |
| [holmes.json](holmes.json) | Бюджет шагов и токенов, параметры LLM, ресурсы Job, deadline, время хранения завершённых Job и адрес шлюза Holmes |
| [omniroute/combos.json](omniroute/combos.json) | Состав, порядок моделей и бюджеты fallback для `ax-free` и `ax-ollama` |
| [omniroute/settings.json](omniroute/settings.json) | Настройки шлюза, лимиты логирования, провайдеры, cooldown/circuit breaker и разрешения ключа AX |
| [agents.json](agents.json) | Профили провайдеров, endpoint, имя переменной модели, параметры запросов |
| [roles/](roles/) | Роли, инструкции, инструменты, память, делегирование, Harness² и бюджеты выполнения |
| [prompts/](prompts/) | Markdown-шаблоны общих инструкций: делегирование, ревью, отчёт, память, Harness2, skills и Holmes |
| [runtime.json](runtime.json) | Роль MCP по умолчанию (`mcp.default_role`), лимиты координации (`workflow`), общие таймауты, ограничения сообщений/инструментов и доказательств, разрешённые имена env |
| [../ax_local/config.json](../ax_local/config.json) | Контекст kind, namespace/workers, разрешённые HTTPS-домены инструментов (`https_hosts`), ресурсы AX Task, глобальный режим инструментов `tool_mode`, прокси и backend сессий |
| [../evals/config.json](../evals/config.json) | Phoenix, общие настройки и варианты `x-evals`; `x-tracing`: постоянный проект трейсов AX, endpoint, очередь и повторы доставки |
| [../memory/config.json](../memory/config.json) | Сервисы Cognee, UI и шлюза; `x-agent`: recall/capture, summary, журнал и таймауты памяти |
| [../pyproject.toml](../pyproject.toml) | Версии образов и зависимостей, включая Phoenix, OmniRoute, Cognee, Holmes, Grafana и kube-state-metrics |

Каждая роль хранится в `roles/<название_роли>.json`, например `roles/planner.json`.
Имя роли берётся из имени файла. В JSON лежат только её настройки (`agent`,
`instructions`, `tools` и другие поля), без внешнего ключа роли и поля `name`.

[Схема ролей](roles/index.html) показывает обязанности, инструменты, навыки и
разрешённые связи делегирования. Откройте HTML в браузере и выберите роль.

Глобальная настройка `tool_mode` в [ax_local/config.json](../ax_local/config.json)
применяется при создании каждого AX worker, включая дочерние роли, задачи cron
и сессии, которые создают воркер заново по сохранённой истории.

- `true` использует список `tools` роли. Это значение по умолчанию.
- `false` добавляет все встроенные локальные инструменты, допустимые
  разрешениями роли на рабочий каталог и shell.

Доступ к MCP, сетевые инструменты, права публикации и делегирование определяются
прежними настройками ролей. Изолированные прогоны Harness² используют собственный
набор инструментов, а evals выбирают режим через `--tool-mode`. Для применения
настройки пересоберите и перезапустите AX API.

В `.env.example` заданы `AX_PRIMARY_PROFILE=omniroute_free` и `OMNIROUTE_FREE_MODEL=ax-free`.
Все новые сессии, делегирования и задачи cron используют это комбо. Порядок
маршрутов — Muse Ember 1.1 и Nemotron 3 Ultra через OpenRouter, затем Nemotron
3.5 Lightning напрямую через NVIDIA.
Для прямых запросов всех ролей к Ollama Cloud задайте в `.env`
`AX_PRIMARY_PROFILE=ollama_cloud` и `OLLAMA_CLOUD_MODEL=deepseek-v4.1-flash:1214`.
Профиль использует `OLLAMA_API_KEY`.
Пустое значение `AX_PRIMARY_PROFILE` возвращает выбор профиля по полю `agent` роли.
Сохранённые чаты продолжают использовать прежний профиль, пока настроены его
модель и ключ.

Модель `sophea/qwen4-35b-a3b:free` закреплена в матрице evals и использует
`SOPHEA_API_KEY` из `.env`. Для прямого профиля `sophea` в AX задайте `SOPHEA_MODEL`.
Каталог Phoenix настраивается в `evals/config.json → x-providers`.

По умолчанию оптимизатор Harness² использует профиль `omniroute_free` и берёт
модель из `OMNIROUTE_FREE_MODEL`. `HARNESS2_IMPROVER_MODEL` переопределяет модель
выбранного профиля и должен указывать на бесплатную модель.
Holmes выбирает свой маршрут через `HOLMES_MODEL`.
`tech_lead` делегирует доступ к репозиторию и выполнение команд специалистам.

## Проверки, GitHub и SonarQube

Инженерные роли `backend_engineer`, `frontend_engineer`, `qa_engineer`,
`code_reviewer` и `security_engineer` читают CI, логи jobs, Code Scanning,
Dependabot и Secret Scanning через GitHub MCP. Значения найденных секретов
скрываются клиентом (`hide_secret=true`). Для этих операций fine-grained PAT
нужны repository permissions **Actions: read**, **Code scanning alerts: read**,
**Dependabot alerts: read** и **Secret scanning alerts: read**. Права записи
в репозиторий и review сохраняются только у прежних ролей.
Backend и reviewer подключаются к `/mcp/x/all`, роли чтения — к
`/mcp/x/all/readonly`; стандартный `/mcp/` не предоставляет весь используемый
каталог CI/security. `bootstrap.sh` и `rebuild-worker.sh` проверяют allowlist каждой роли через
реальный discovery перед публикацией образа и переключением worker/API.
Несовпадение каталога останавливает накатку с именами роли и инструментов.
В workflow ошибка `mcp_catalog_mismatch` блокирует новые запуски той же роли
с неизменёнными MCP-настройками; исправленная конфигурация или новый workflow
может повторить запуск. Сетевые таймауты обрабатываются отдельно.

SonarQube MCP запускается Compose на `127.0.0.1:8065` в режиме чтения.
Он использует существующий `SONAR_TOKEN` из `.env` как Bearer при каждом запросе;
в конфигурации сервера токена нет. Организация задаётся `SONAR_ORG` (по умолчанию `yauhenipo`).
Доступны issues, Quality Gate, метрики, hotspots и детали покрытия по PR.
Версия и digest образа закреплены в `pyproject.toml`.
Подключение `optional` позволяет продолжить работу при ошибке каталога.
В активном AX workflow при подтверждённом обрыве связи со шлюзом или
SonarCloud действует [ожидание сети](../ax_local/README.md#ax-network-wait).

`run_checks` запускает argv-команду в checkout внутри `/workspace` и возвращает
SHA до/после, количество изменённых файлов, код выхода, таймаут, сводку и путь
к полному логу (`read_tool_output`). Пример аргументов:

```json
{"directory":"popot-agents","command":["python","-m","pytest","-q","-rs","tests/test_postgres_store.py"],"postgres":true}
```

Агент может запускать полный `pytest` через доступные ему `bash` или `run_checks`
до локального коммита, в том числе сразу после правки в одной команде Bash.
Результат на изменённом рабочем дереве не подтверждает проверку коммита. В пределах рабочего
хода AX может вернуть предыдущий результат полного прогона без PostgreSQL при
совпадении каталога, команды, чистого SHA и окружения запуска. `reused: true`
указывает на прежний прогон и его лог. `fresh: true` запускает новый прогон.

При `postgres=true` создаётся временный PostgreSQL той же major-версии, что в
build pins (сейчас 17), с отдельным Unix socket и отключённым TCP. В окружение
проверки добавляются `PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE` и
`AGENT_TEST_POSTGRES=1`; кластер удаляется после выполнения, ошибки или таймаута.
GitHub, Sonar, provider и runtime credentials не передаются. Зависимости проекта
должны быть установлены в worker или его workspace заранее.
В инструкциях bash-ролей список `Runtime credential availability` показывает
наличие выбранных переменных по именам, без значений. Отсутствие `gh` или
`GH_TOKEN` не означает отсутствия `GITHUB_PERSONAL_ACCESS_TOKEN`.

Применение: `bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"`, затем новая сессия агента.
Существующие сессии могут сохранять прежние инструменты и настройки роли.

## Документация Context7

`tech_lead`, `backend_engineer`, `frontend_engineer`, `qa_engineer` и `code_reviewer`
получают HTTPS MCP `https://mcp.context7.com/mcp` с allowlist из
`resolve-library-id` и `query-docs`. По умолчанию используется публичный доступ без
ключа с лимитами Context7. Сервер помечен `optional: true`: ошибка подключения
или таймаут не останавливают остальные инструменты. Runtime сообщает об отсутствии
документации; следующая попытка discovery в той же живой сессии возможна после
`timeouts.mcp_discovery_seconds`. Обязательные MCP-серверы сохраняют прежнее поведение.

Агент сначала проверяет версию зависимости проекта, затем ищет библиотеку и
документацию для этой версии. Если нужной версии нет, он явно сообщает об этом и
проверяет установленные исходники или официальную документацию разрешёнными средствами.

Для собственного API-ключа добавьте его имя в `runtime.json → role_env_names`
и `env_names` нужных ролей, задайте значение в `.env`, затем добавьте
`"bearer_token_env": "CONTEXT7_API_KEY"` в их подключение Context7.
Значение ключа в JSON не записывается. При указанном `bearer_token_env` клиент
требует выбранный ключ и не переключается на анонимный доступ.

`limits.artifact_bytes` ограничивает суммарные исходные байты экспортируемых
артефактов (по умолчанию 5 МиБ). Текст дополнительно ограничен суммарным
`limits.tool_output_chars`; подробности передачи — в
[AX operations](../ax_local/README.md#автономное-выполнение).

## Применение изменений

Команды можно запускать из любого каталога этого репозитория. Для AX нужен Python 3.11+.

**Phoenix** — секреты `PHOENIX_SECRET`, `PHOENIX_ADMIN_SECRET` и
`PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD` задаются в корневом `.env`.
Настройки сервиса находятся в `evals/config.json`, образ с digest —
в `pyproject.toml → tool.popot.build.PHOENIX_IMAGE`.
`x-tracing` в том же JSON управляет постоянным экспортом всех рабочих ролей
в отдельный проект. После его изменения пересоберите API/worker через
`bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"`; подробности — в [гайде](../evals/README.md#постоянные-трейсы-ax).
Код v2 сохраняет LLM/tool payload после маскирования известных секретов. HTTP/MCP скрывают транспортные ключи. OmniRoute использует `credentialRedactionEnabled=true`. Исторические записи сохраняют прежний формат.

```bash
bash "$(git rev-parse --show-toplevel)/evals/up.sh"
```

`ax_local/up.sh` вызывает этот запуск автоматически. После готовности Phoenix
bootstrap создаёт или обновляет подключения из `evals/config.json → x-providers`.
Ключи читаются из `.env` только контейнером `phoenix-init`; сохраняются штатным
API Phoenix в зашифрованном виде. Пустой ключ пропускает соответствующее
подключение; ранее сохранённое подключение автоматически не удаляется.
Повторный запуск сохраняет ID, применяет новые ключи и проверяет результат.
`models` задаёт список в меню Phoenix, `extra_body` — параметры запросов по
умолчанию (включая обязательные `tags` Nous). Настройки браузерного Default Model
остаются пользовательским предпочтением. Подробности — в [гайде](../evals/README.md#phoenix).

**Cognee** — после правок `memory/config.json → services`:

```bash
bash "$(git rev-parse --show-toplevel)/memory/up.sh"
```

Оба Compose-файла подключают соседний `config.json` штатным `extends`.
Пароли остаются в корневом `.env`. Параметры интеграции агентов с Cognee,
включая таймауты `memory_*`, находятся в `memory/config.json → x-agent`.
После их изменения пересоберите worker/API/MCP через `bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"`
и начните новую сессию. Для прямых Python-запусков другой файл выбирается
через `POPOT_MEMORY_CONFIG` до старта процесса.
Общие `tool_evidence_chars` и `tool_evidence_count` остаются в `runtime.json → limits`:
они используются и для итоговых отчётов при отключённом Cognee.

**Мониторинг** — после правок `monitoring.json`:

```bash
cd "$(git rev-parse --show-toplevel)" && python3 -m ax_local.cluster.resource_monitoring install
```

Установщик сначала применяет изменённые ресурсы Prometheus и ждёт его готовности,
чтобы восстановить pod после OOM. Затем проверяет конфигурацию через `promtool`, обновляет
ConfigMap/deployment и дожидается готовности Grafana, Prometheus и
kube-state-metrics и Collector. После готовности сервисов установщик восстанавливает
последние опубликованные метрики из постоянной базы Prometheus, без файлов
`reports/evals/` и повторных вызовов моделей. История хранится на PVC
`prometheus-resource-data`. Для блоков TSDB действуют два предела хранения, 14 дней и 5 GB.
При быстром росте объёма история может быть короче. Раскатка сохраняет PVC.
В локальном Jaeger хранятся до 10 000 трассировок в оперативной памяти
с лимитом контейнера 512 МиБ. Перезапуск Jaeger очищает его историю.
Те же настройки применяются при `up.sh` и `rebuild-worker.sh`.
У каждого сервиса CPU/память лежат рядом с остальными настройками, в `resources`.
Prometheus имеет лимит памяти 2Gi и requests 100m/512Mi: лимита 512Mi
оказалось недостаточно при накоплении истории метрик. У OTEL `resources: {}`. Пропущенный лимит означает отсутствие
этого ограничения; пустой блок сохраняет работу без явно заданных ресурсов.
Заданные значения проверяются: 25m–4 CPU и 32Mi–4Gi, requests ≤ limits.
Оператор при изменении ресурсов требует полный блок requests/limits с CPU/памятью.
Настройки Grafana и kube-state-metrics должны оставаться в файле.

**Holmes** — `holmes.json` читается при создании нового исследования через роль
или CLI. Настройки и runner передаются в Job через ConfigMap; отдельная сборка
образа для изменения этих значений не нужна. Уже работающие исследования
лучше завершить до обновления общих ConfigMap. Подготовить окружение без LLM:

```bash
cd "$(git rev-parse --show-toplevel)" && python3 -m ax_local.cluster.holmes --prepare
```

`max_steps` ограничивает цикл инструментов; `max_output_tokens` передаётся
в native `OVERRIDE_MAX_OUTPUT_TOKEN`, `llm_args` — аргументы клиента LLM.
Модель и ключ берутся из `.env`, а не из `holmes.json`.

**OmniRoute** — после правок `omniroute/settings.json`, `omniroute/combos.json`
или моделей в `../evals/config.json → x-evals.variants`:

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/compose.sh" run --rm omniroute-init
```

Bootstrap использует секреты из `.env` и сверяет результат с JSON. Повторный
запуск применяет конфигурацию репозитория, включая сохранённые оператором комбо.
Режим компрессии задаётся только в `omniroute/settings.json → compression.defaultMode`
(сейчас `lite`). Управляемые маршруты наследуют его без `compressionMode`;
bootstrap удаляет прежние переопределения из сохранённых комбо. Глобальный
`compression.enabled` включает механизм, а `apiKey.permissions.compressionEnabled`
отдельно разрешает его конкретному ключу. Это разные ограничения; режим у них не задаётся.
Агрессивные режимы и RTK не включены.
`comboDefaults` в том же файле задаёт общую стратегию `priority` и политику повторов.
В `combos.json` остаются состав маршрута, его особые таймауты и исключения из общей
политики. Имя берётся из ключа объекта, `maxGlobalAttempts` — из числа targets,
если явно не переопределён. При обновлении отправляются только изменённые поля:
смена режима компрессии не перезаписывает список моделей и не сбрасывает его sticky-историю.
Оператор использует те же общие значения и сохраняет только изменённый состав моделей;
если общая политика изменилась после согласования плана, требуется новый план.
`routing.failedTargetCooldownSeconds` задаёт задержку возврата к ошибочной модели
в одном workflow run (300 секунд). Дочерние сессии с тем же `run_id` разделяют
это ограничение; другой запуск имеет отдельное состояние. Комбо немедленно
переходит к следующей доступной модели по своему порядку. Пропущенные вызовы
не продлевают задержку, после её истечения модель снова участвует в выборе.
Штатные ограничения квоты и cooldown шлюза продолжают действовать и могут
удерживать модель дольше. Состояние run хранится в процессе OmniRoute и
сбрасывается при его перезапуске. Для применения этой настройки перезапустите
шлюз: `bash "$(git rev-parse --show-toplevel)/ax_local/compose.sh" up -d --no-deps --force-recreate omniroute`.
Исходные пользовательские требования runtime отдельно передаёт в системном
блоке текущей задачи, чтобы они сохранялись при сокращении истории шлюзом.
`quotaPreflight.enabled=true` позволяет пропускать известную исчерпанную квоту;
это не восстанавливает баланс провайдера. У бесплатного комбо до 180 секунд на модель
и до 480 секунд на весь каскад из трёх моделей в пределах deadline worker.
Модели evals автоматически добавляются в разрешения ключа вместе с targets комбо
и ручными `apiKey.permissions.allowedModels`. Дублировать варианты evals в этом
списке не нужно. Провайдер модели должен быть настроен в `omniroute/settings.json`.
При раскатке через `ax_local/up.sh` или `ax_local/rebuild-worker.sh` изменение
любого из трёх конфигов или `ax_local/omniroute.py` повторно запускает настройку шлюза.

**Роли, профили, runtime, `.env`** — перезапустите API/MCP со свежим worker:

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"
```

**Версии сервисов или полное окружение**:

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"
```

Топология Docker и хранилища остаются в `ax_local/compose.yaml`,
`memory/compose*.yaml` и `evals/compose.yaml`. Порты и healthchecks памяти,
параметры Phoenix вынесены в соседние `config.json`; Grafana публикуется port-forward
на `127.0.0.1:3002`. PVC и данные сервисов сохраняются отдельно от JSON.
Определение панелей Grafana остаётся в `ax_local/cluster/resource_dashboard.py`.

Роль `project_operator` может менять только состав управляемых комбо и ресурсы
поддерживаемых deployment, а также перезапускать их. Она показывает план и
применяет его после `/apply change-...` в том же чате. При изменении ресурсов
оператор сохраняет остальные настройки сервисов в `monitoring.json`. Остальные
настройки редактируются пользователем; оператору доступны только перечисленные операции.

Каждая роль координирует задачу автоматически, включая дочерние роли; переключателя
enable/disable нет. Общие лимиты берутся из `runtime.json → workflow`; необязательный блок
`"coordination": {"turn_seconds": 900}` в роли переопределяет `max_turns`,
`total_seconds`, `turn_seconds`, `max_no_progress`, `verification_reserve_seconds`, `max_child_recoveries`. `max_concurrent` остаётся общим
лимитом корневых задач сервера. Дочерние координаторы наследуют deadline родителя.
Каждая роль делегирует только специалистам своего `allowed_roles`, согласно обязанностям; циклы запрещены,
глубина ограничена A2A. Инструменты и внешние разрешения ролей сохраняются.

`workflow.verification_reserve_seconds` задаёт резерв на проверку и исправления
внутри общего времени, по умолчанию 3600 секунд. Для коротких задач он ограничен
четвертью `total_seconds`: `min(verification_reserve_seconds, total_seconds / 4)`.
При стандартных 14400 секундах и 16 ходах первичная реализация получает окно до 10800-й секунды,
а оставшиеся 3600 секунд — независимые review/QA и исправления. Граница фиксируется
при создании workflow run и не сдвигается при продолжении; старые сохранённые
запуски без этой границы не получают её задним числом. Отдельный резерв
`model.final_answer_reserve_seconds` составляет 240 секунд.

`workflow.max_child_recoveries` разрешает до четырёх восстановлений той же дочерней
сессии после лимита ходов в пределах исходного deadline. Начиная со второй попытки нужны
новые квитанции проверок: изменившаяся ревизия, команда или результат. Повтор того
же теста с тем же результатом и новая формулировка отчёта не открывают попытку.
Лимиты отсутствия продвижения и внешние разрешения сохраняются.
По умолчанию Pi работает до завершения задачи или дедлайна хода. Роль может
задать лимит `max_tool_rounds` от 1 до 200. Для CLI значение `{max_turns}` по
умолчанию берётся из `model.default_max_tool_rounds` (100). MCP ждёт до 115200 секунд с учётом очереди, подготовки AX и сетевых пауз до 86400 секунд суммарно на запуск. У самой задачи
свой четырёхчасовой deadline. Роли с явными меньшими лимитами сохраняют их.
