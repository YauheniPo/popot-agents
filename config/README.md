# Настройки локального проекта

Секреты хранятся в корневом `.env`, примеры переменных — в `.env.example`.
В JSON записываются настройки и имена переменных окружения, без значений ключей.

| Файл | Что менять |
| --- | --- |
| [monitoring.json](monitoring.json) | Настройки Grafana/Prometheus и секции `resources` для Grafana, Prometheus, kube-state-metrics и OTEL |
| [holmes.json](holmes.json) | Лимиты автоматической диагностики, бюджет шагов и токенов, параметры LLM, ресурсы Job, deadline, время хранения завершённых Job и адрес шлюза Holmes |
| [omniroute/combos.json](omniroute/combos.json) | Состав, порядок моделей и бюджеты fallback для `ax-free` и `ax-ollama` |
| [omniroute/settings.json](omniroute/settings.json) | Настройки шлюза, лимиты логирования, провайдеры, cooldown/circuit breaker и разрешения ключа AX |
| [agents.json](agents.json) | Профили провайдеров, endpoint, имя переменной модели, параметры запросов |
| [roles/](roles/) | Роли, инструкции, инструменты, память, делегирование, Harness² и бюджеты выполнения |
| [git_checks.json](git_checks.json) | Профили проверок Pi перед коммитом и отправкой ветки |
| [prompts/](prompts/) | Markdown-шаблоны общих инструкций: делегирование, ревью, отчёт, память, Harness2, skills и Holmes |
| [runtime.json](runtime.json) | Роль MCP по умолчанию (`mcp.default_role`), лимиты координации (`workflow`), общие таймауты, ограничения сообщений/инструментов и доказательств, разрешённые имена env |
| [../ax_local/config.json](../ax_local/config.json) | Контекст kind, namespace/workers, разрешённые HTTPS-домены инструментов (`https_hosts`), ресурсы AX Task, глобальный режим инструментов `tool_mode`, прокси и backend сессий |
| [../evals/config.json](../evals/config.json) | Phoenix, общие настройки и варианты `x-evals`; `x-tracing`: постоянный проект трейсов AX, endpoint, очередь и повторы доставки |
| [../memory/config.json](../memory/config.json) | Сервисы Cognee, UI и шлюза; `x-agent`: recall/capture, summary, журнал и таймауты памяти |
| [../pyproject.toml](../pyproject.toml) | Версии образов и зависимостей, включая Phoenix, OmniRoute, Cognee, Holmes, Grafana и kube-state-metrics |

Каждая роль хранится в `roles/<название_роли>.json`, например `roles/planner.json`.
Имя роли берётся из имени файла. В JSON лежат только её настройки (`agent`,
`instructions`, `tools` и другие поля), без внешнего ключа роли и поля `name`.

Агент сам решает, когда открыть [руководство по публикации](../skills/engineering/ax-workflow/pull-requests.md)
через `read_skill`. Для этого роли нужен навык `engineering/ax-workflow`.
Уберите поле `publication_policy` из собственных JSON-конфигураций ролей перед
обновлением. AX передаёт ограничения пользователя при делегировании и отдельно
проверяет права и согласование публикации.

[Схема ролей](roles/index.html) показывает обязанности, инструменты, навыки и
разрешённые связи делегирования. Откройте HTML в браузере и выберите роль.

Глобальная настройка `tool_mode` в [ax_local/config.json](../ax_local/config.json)
применяется при создании каждого AX worker, включая дочерние роли, задачи cron
и сессии, которые создают воркер заново по сохранённой истории.

- `true` использует список `tools` роли.
- `false` задан в конфигурации проекта. Для постоянного рабочего каталога
  AX добавляет `read_file`, `write_file`, `read_tool_output` и при наличии
  разрешения `shell` также `bash`. Воркер с Bash или MCP может читать
  сохранённый вывод через `read_tool_output` в обоих режимах.

Все десять рабочих ролей могут запускать Python 3 и `date -u` через `bash`.
У `chat`, `analyst`, `tech_lead` и `project_operator` задано
`permissions.workspace: "temporary"`. Их команды запускаются от отдельного
пользователя во временном каталоге без доступа к `/workspace` и ключам сервисов.
Файлы доступны до завершения процесса воркера. Параметр `directory` недоступен.
У `planner` сохраняется рабочий каталог со спецификациями, токена GitHub у него нет.

`run_checks`, `calculate` и `utc_time` требуют явного указания в `tools`.
Калькулятор доступен для совместимости со старыми конфигурациями.
У `cron_demo` оставлены только часы без shell и сети.

Доступ к MCP, сетевые инструменты, права публикации и делегирование определяются
прежними настройками ролей. Изолированные прогоны Harness² используют собственный
набор инструментов, а evals выбирают режим через `--tool-mode`. Для применения
настройки пересоберите и перезапустите AX API.

Все десять рабочих ролей могут искать публичные источники через `web_search`
и читать HTTPS-страницы через `web_fetch`. Для этого нужны явное указание
инструмента в `tools`, разрешение `permissions.internet: true` и
`OLLAMA_API_KEY` у AX API. Без ключа AX скрывает оба инструмента.
У демонстрационной роли `cron_demo` сетевых прав нет.

Запросы и URL передаются в [Ollama](https://docs.ollama.com/capabilities/web-search)
при любом профиле модели. Используйте только публичные данные. Ключ остаётся
в AX API. Прямые подключения из shell и MCP по-прежнему ограничены шлюзом AX
и списком `https_hosts` в [ax_local/config.json](../ax_local/config.json).

В `.env.example` заданы `AX_PRIMARY_PROFILE=omniroute_free` и `OMNIROUTE_FREE_MODEL=ax-free`.
Все новые сессии, делегирования и задачи cron используют это комбо. Порядок
маршрутов — Muse Ember 1.1 и Nemotron 3 Ultra через OpenRouter, затем Nemotron
3.5 Lightning напрямую через NVIDIA.
Для прямых запросов всех ролей к Ollama Cloud задайте в `.env`
`AX_PRIMARY_PROFILE=ollama_cloud` и `OLLAMA_CLOUD_MODEL=deepseek-v4.1-flash:1017`.
Профиль использует `OLLAMA_API_KEY`.
Пустое значение `AX_PRIMARY_PROFILE` возвращает выбор профиля по полю `agent` роли.
Сохранённые чаты продолжают использовать прежний профиль, пока настроены его
модель и ключ.

Модель `sophea/qwen4-35b-a3b:free` закреплена в матрице evals и использует
`SOPHEA_API_KEY` из `.env`. Для прямого профиля `sophea` в AX задайте `SOPHEA_MODEL`.
Каталог Phoenix настраивается в `evals/config.json → x-providers`.

Во всех ролях включён Harness². [Режимы и лимиты ролей](../ax_local/README.md#harness2-для-ролей-ax)
задают способ сравнения вариантов и максимальное время подготовки новой задачи.
По умолчанию оптимизатор Harness² использует профиль `omniroute_free` и берёт
модель из `OMNIROUTE_FREE_MODEL`. Для бесплатных профилей можно выбрать
`ax-free` или модель с суффиксом `:free` через `HARNESS2_IMPROVER_MODEL`.
Платная оптимизация включается отдельно через `HARNESS2_IMPROVER_PROFILE=ollama_cloud`
в локальном `.env`. Она использует `OLLAMA_CLOUD_MODEL` и `OLLAMA_API_KEY`.
Оставьте `HARNESS2_IMPROVER_MODEL` пустым. Выбор основной модели через
`AX_PRIMARY_PROFILE` сам по себе платную оптимизацию не включает.
Holmes выбирает свой маршрут через `HOLMES_MODEL`.
`tech_lead` делегирует работу с репозиторием специалистам.

## Git checks в Pi

Модель вызывает `bash` или `run_checks` из списка инструментов роли.
Профили из [git_checks.json](git_checks.json) применяет сам AX. После
`git_clone` агент видит подходящие команды в поле `git_checks` результата.
Вызвать профиль по имени как отдельный инструмент нельзя.

В [backend_engineer](roles/backend_engineer.json) и [frontend_engineer](roles/frontend_engineer.json)
порядок проверок задаёт поле роли `git_checks`. Удалите поле или укажите пустой
список, чтобы отключить их для роли. Роли нужны `bash`, `run_checks` и разрешение
на shell. Сам профиль прав не добавляет.

```json
{
  "git_checks": ["popot_adaptive", "popot", "npm", "pytest", "python", "go"]
}
```

Обе инженерные роли по умолчанию используют [профиль](git_checks.json) `popot_adaptive`.
Перед коммитом `bash scripts/check.sh --adaptive` выбирает режим по локальной базе
`.testmondata.ax`. Без неё, при ошибке чтения, смене Python, платформы, пакетов,
настроек pytest или lock-файлов запускается `--fast`. При совместимой базе
`--affected` выполняет статические проверки и выбирает тесты Python через testmon.
Строка `Adaptive checks selected` в логе показывает выбор.

Перед push остаётся `--full` с PostgreSQL. При наличии плагина один запуск pytest
собирает покрытие ветвей и зависимости по каждому тесту. После успешного прогона
Python [обработчик](../scripts/testmon_cache.py) обновляет индекс. В XML остаются
исходные каталоги покрытия. Код, вызываемый в отдельных процессах, и изменения
данных могут ускользнуть от выборочных тестов. Полная проверка от индекса не зависит.

Если в ветке ещё нет обработчика, следующий профиль `popot` сохраняет прежний
режим. Для постоянного `--fast` уберите `popot_adaptive` из списка роли.
Для принудительного `--affected` поставьте `popot_affected` первым. Его отдельная
база `.testmondata` при первом запуске требует всего набора Python.
Для стороннего проекта с `pytest.ini` можно поставить `pytest_affected` перед
`pytest` и добавить `.testmondata*` в его `.gitignore`. В образе worker и CI
плагин установлен. Локально нужна группа `python -m pip install --group selective`.

У ролей с `git_checks` параметр `"project_diagnostics": true` включён по умолчанию.
После `git_clone`, в том числе с `assigned_pr=true`, агент получает
список найденных файлов проекта, версию Python и доступность Node.js, npm, Go и Java.
Для Python проверяется согласованность установленных пакетов через `pip check`.
Если есть `package.json`, `package-lock.json` и `node_modules`, worker запускает
`npm ls --depth=0 --offline --ignore-scripts`. На каждую команду отводится до 5 секунд.
Агент видит статус и путь к логу. Зависимости на этом этапе не устанавливаются.
Значение `false` отключает диагностику и сохраняет проверки Git.

Для каждого этапа worker берёт **первый подходящий профиль** из этого списка.
Должны существовать все пути из `files` относительно корня репозитория и команда
для нужного этапа. Для `npm run` нужен также соответствующий script в `package.json`.
Например, при наличии только npm-скрипта `lint` он может сработать перед коммитом,
а перед push будет выбран следующий подходящий профиль. Если ничего не подходит,
этап пропускается. Профили `make`, `pre_commit`, `maven` и `gradle` подключаются явно.
Для `pre_commit` установите в worker программу `pre-commit` и добавьте файлы в индекс
отдельным вызовом перед коммитом. Для Maven и Gradle нужны JDK и wrapper проекта.
Стандартный образ worker не содержит JDK и `pre-commit`.

В этом проекте профиль `popot` запускает `bash scripts/check.sh --fast` перед
`git commit` и `bash scripts/check.sh --full` с временной PostgreSQL перед
`git push`. Диагностика `--runtime` выполняется на хосте отдельно. При автоматической
подготовке PR worker сообщает модели команды и доступность исполняемых файлов.
Сами проверки выполняются при вызове Git через инструмент `bash` в Pi.
Используйте отдельные вызовы с `directory` для коммита и push. Вложенные вызовы
в произвольных скриптах, записи через GitHub MCP и Git в терминале пользователя
этот механизм не контролирует.

Для новой команды добавьте профиль в [git_checks.json](git_checks.json) сборки AX
и поставьте его имя перед более общими профилями роли. Например, для проекта с
собственным Makefile можно добавить такой элемент верхнего уровня.

```json
{
  "service": {
    "files": ["Makefile", "service/pyproject.toml"],
    "before_commit": {"command": ["make", "lint"]},
    "before_push": {"command": ["make", "test"], "postgres": true}
  }
}
```

Достаточно одного этапа. `command` задаётся массивом аргументов для `run_checks`.
Укажите `npm_ci` как список каталогов, если нужна установка зависимостей. При
наличии `package.json` и `package-lock.json` и отсутствии `node_modules` worker
выполнит `npm ci --ignore-scripts --omit=optional --no-audit --no-fund`.
Команды проверок могут выполнять код репозитория в песочнице.

При ошибке Git-операция не начинается. Агент получает причину, а для упавшей
команды также конец вывода и путь к логу. После исправления нужно повторить
операцию. Незакрытый сбой сохраняется при продолжении задачи.
Для push с включёнными профилями нужен чистый рабочий каталог на отправляемом
коммите. Успешный результат `run_checks` можно использовать повторно при совпадении
SHA, каталога, аргументов и режима PostgreSQL. Правила согласования публикаций
остаются в силе. События `git_check_started` и `git_check_finished` видны в трассе.

Проверьте конфигурацию командой `python3 -m ax_local.preflight --config`.
Для применения пересоберите worker и API через `bash ax_local/rebuild-worker.sh`
и начните новую сессию. Перед перезапуском сохраните работу из активных песочниц.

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

Модель выбирает источник документации. [Справочник по работе с API](../skills/engineering/ax-workflow/inspection.md)
описывает проверку версии зависимости, поиск документации через Context7
и сверку с установленными исходниками.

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
Также инициализируется [запуск AX из Phoenix](../evals/README.md#запуск-ax-из-phoenix).
Модели агентов берутся из `x-evals.variants`, внешние судьи из `x-providers`.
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
ConfigMap/deployment и дожидается готовности Grafana, Prometheus,
kube-state-metrics и Collector. Устанавливаются панели ресурсов и памяти.
История хранится на PVC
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

**Holmes** — AX API читает секцию `automatic` при старте. Для отключения
[автоматических расследований](../ax_local/README.md#автоматическая-диагностика)
задайте `enabled=false` и перезапустите API. Настройки `cooldown_seconds`
и `max_jobs_per_day` ограничивают частоту запуска только через `ax-free`.
Для сохранения суточного лимита оставьте `ttl_seconds_after_finished` не меньше 86400.

Остальные параметры читаются при создании Job через API или CLI. Настройки и
runner передаются в Job через ConfigMap. Уже работающие исследования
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

`workflow.verification_reserve_seconds` даёт модели ориентир для планирования
проверок и исправлений. По умолчанию это 3600 секунд в пределах общего
`total_seconds`. Модель сама выбирает момент перехода к проверкам.
AX соблюдает общий срок и отдельный резерв финального ответа
`model.final_answer_reserve_seconds` (240 секунд). В старых запусках сохраняется
явно записанная граница `implementationDeadlineAt`.

`workflow.max_child_recoveries` разрешает до четырёх восстановлений той же дочерней
сессии после лимита ходов в пределах исходного deadline. Начиная со второй попытки нужны
новые квитанции проверок: изменившаяся ревизия, команда или результат. Повтор того
же теста с тем же результатом и новая формулировка отчёта не открывают попытку.
Лимиты отсутствия продвижения и внешние разрешения сохраняются.
По умолчанию Pi работает до завершения задачи или дедлайна хода. Роль может
задать лимит `max_tool_rounds` от 1 до 200. Для CLI значение `{max_turns}` по
умолчанию берётся из `model.default_max_tool_rounds` (100). MCP ждёт до 115200 секунд с учётом очереди, подготовки AX и сетевых пауз до 86400 секунд суммарно на запуск. У самой задачи
свой четырёхчасовой deadline. Роли с явными меньшими лимитами сохраняют их.
