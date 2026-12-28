# Навыки для агентов

Импортированы 15 навыков из [mattpocock/skills](https://github.com/mattpocock/skills/tree/a496f5513d4a4cf889bc48e189e579f4b0bdf6aa/skills)
на коммите `a496f5513d4a4cf889bc48e189e579f4b0bdf6aa`.
Исходные файлы скопированы без изменений вместе со
справочниками, шаблонами и `agents/`. Лицензия: [MIT](LICENSE.mattpocock).

Из [pproenca/dot-skills](https://github.com/pproenca/dot-skills/tree/cf93c57cac89d6fc3e4194686000411567f5caf3/skills/.curated/code-simplifier)
импортирован `code-simplifier` на коммите `cf93c57cac89d6fc3e4194686000411567f5caf3`.
Каталог `skills/.curated/code-simplifier` целиком скопирован без изменений в
[`engineering/code-simplifier`](engineering/code-simplifier/SKILL.md), включая справочники,
шаблон и metadata. Лицензия: [MIT](LICENSE.pproenca).

Версии и SHA-256 каждого файла: [upstream.json](upstream.json). Основной источник
сохранён в корне манифеста; дополнительные источники перечислены в
`additional_sources` со своими каталогами, коммитами, хешами и лицензиями.
При сравнении 27 декабря 2026 с
[`mattpocock/skills`](https://github.com/mattpocock/skills/tree/688f28b1fffc493a91d0d92f4a41ec1a8a853194/skills)
обнаружены изменения в `grilling`, `handoff`, `domain-modeling`, `to-tickets`,
`prototype`, `tdd`, `code-review`, `setup-matt-pocock-skills` и `retro`.
Остальные шесть импортов из этого источника, `code-simplifier` из
[`pproenca/dot-skills`](https://github.com/pproenca/dot-skills/tree/cf93c57cac89d6fc3e4194686000411567f5caf3/skills/.curated/code-simplifier)
и обе лицензии совпали. В проекте сохранены версии из манифеста.

## Подборка по ролям

Роли сверены с `config/roles/`. Один навык может использоваться несколькими
ролями; достаточно одной копии его каталога. Конкретные назначения заданы в `config/roles/`.

| Каталог в исходном репозитории | Роли | Назначение |
| --- | --- | --- |
| `skills/productivity/grilling` | `planner`, `analyst` | Уточнение требований, решений и предположений |
| `skills/productivity/handoff` | `planner`, `tech_lead`, `backend_engineer`, `frontend_engineer`, `code_reviewer`, `project_operator`, `security_engineer` | Передача контекста следующему агенту |
| `skills/engineering/grill-with-docs` | `planner` | Обсуждение с фиксацией общего словаря и архитектурных решений |
| `skills/engineering/domain-modeling` | `planner`, `tech_lead` | Общий словарь предметной области и проверка модели на сценариях |
| `skills/engineering/to-spec` | `planner`, `tech_lead` | Спецификация, пользовательские истории и решения по тестированию |
| `skills/engineering/to-tickets` | `planner`, `tech_lead` | Декомпозиция работы с зависимостями |
| `skills/engineering/prototype` | `frontend_engineer` | Проверка вариантов интерфейса и моделей состояния прототипами |
| `skills/engineering/codebase-design` | `tech_lead`, `backend_engineer`, `frontend_engineer`, `code_reviewer`, `qa_engineer`, `project_operator`, `security_engineer` | Границы модулей, интерфейсы и тестируемость |
| `skills/engineering/tdd` | `backend_engineer`, `frontend_engineer`, `code_reviewer`, `qa_engineer`, `security_engineer` | Тестирование поведения через публичные интерфейсы |
| `skills/engineering/diagnosing-bugs` | `backend_engineer`, `frontend_engineer`, `code_reviewer`, `qa_engineer`, `project_operator`, `security_engineer` | Воспроизведение и диагностика ошибок, регрессионная проверка |
| `skills/engineering/code-review` | `planner`, `tech_lead`, `backend_engineer`, `frontend_engineer`, `code_reviewer`, `qa_engineer` | Проверка изменений по требованиям и стандартам кода |
| `skills/engineering/setup-matt-pocock-skills` | `planner`, `tech_lead`, `backend_engineer`, `frontend_engineer`, `qa_engineer` | Справочники трекера и доменной документации |
| `skills/engineering/pr` | `backend_engineer`, `frontend_engineer` | Описание PR с результатами проверок и оценкой последствий изменений |
| `skills/productivity/writing-for-agents` | `planner`, `backend_engineer`, `frontend_engineer` | Написание навыков и инструкций для агентов; справочник для `retro` |
| `skills/engineering/retro` | `planner` | Ретроспектива сессии по явному запросу пользователя |
| `skills/.curated/code-simplifier` (pproenca) | `backend_engineer`, `frontend_engineer`, `qa_engineer`, `code_reviewer` | Упрощение изменённого кода и тестов с сохранением поведения; проверка читаемости при ревью |

Для `chat` и `cron_demo` специальные навыки из этого набора не нужны.

Локальный [operations/runtime-evals](operations/runtime-evals/SKILL.md) выбран
для `project_operator`: запуск оценщика, публикация CODE-аннотаций с ключом роли,
чтение отчётов, проверка полноты traces и границы сравнения harness. Он не входит
в upstream-манифест и не предоставляет права запуска host benchmark.

Для `security_engineer` добавлен локальный навык
[`engineering/security-review`](engineering/security-review/SKILL.md): модель угроз,
проверка достижимости уязвимостей, безопасное воспроизведение и проверка исправленного SHA.
Он написан в этом проекте и не входит в импортированный upstream-манифест.
Роль также использует `codebase-design`, `diagnosing-bugs`, `tdd` и `handoff`;
навыки не дают ей права на коммиты, PR или публикацию уязвимостей.

Дополнительно импортирован `engineering/setup-matt-pocock-skills`: на него
ссылаются навыки спецификации, декомпозиции и ревью. Это справочник настройки
трекера и доменной документации; добавление в список не запускает настройку.

Локальный [engineering/ax-workflow](engineering/ax-workflow/SKILL.md) доступен
ролям `planner`, `tech_lead`, `backend_engineer`, `frontend_engineer`,
`code_reviewer`, `qa_engineer` и `security_engineer`. Он содержит отдельные
справочники по делегированию, [публикации изменений, PR и CI](engineering/ax-workflow/pull-requests.md),
работе с shell и документацией API,
диагностике, [проверкам в браузере](engineering/ax-workflow/browser.md) и публикации ревью.

У `planner` в каталоге есть `grill-with-docs` и его зависимости `grilling`
и `domain-modeling`. Шаблоны словаря и ADR можно открыть по запросу.
`to-spec` и `to-tickets` дают спецификацию и задачи с
зависимостями; `code-review` — две оси проверки (стандарты и соответствие spec),
`handoff` — передачу контекста. В роли уже задан локальный режим drafts в
`/workspace/specs`; справочники setup не запускают настройку репозитория или
публикацию в трекер. Внешняя публикация требует разрешения пользователя.

`pr` помогает backend и frontend подготовить описание PR с доказательствами.
`writing-for-agents` добавляет правила написания инструкций и справочник
`SKILL-MECHANICS.md`. Состав прав и инструментов ролей задаётся отдельно.

`code-simplifier` применяется при упрощении кода, тестов и проверке читаемости.
Ревьюер использует его для оценки и рекомендаций в пределах своей роли.
Справочники читаются по необходимости; полный свод `AGENTS.md` не загружается
в каждый запрос. Импорт не запускает рефакторинг автоматически.

`retro` доступен planner по явному запросу пользователя. Он разбирает текущую
сессию или предоставленные материалы и предлагает улучшения окружения агента.
Его зависимость `writing-for-agents` включена в тот же набор навыков.

`research` не импортирован. Для фоновых задач AX использует
`delegate_task` и получает результаты через `await_tasks`.

`implement-spec` не подключён: он предполагает общий репозиторий, worktree и
слияние веток. `wayfinder` полезен для больших исследований на много сессий,
но его полный сценарий требует research/prototype-процессов, доступного всем
участникам трекера и отдельных решений с пользователем. Это отдельный режим,
а не обязательный шаг каждой задачи planner. `ask-matt` — маршрутизатор всей
подборки автора; здесь маршрутизацию задают роль и каталог `delegate_task`.

## Конфигурация

В файле роли `config/roles/<role>.json` укажите пути каталогов относительно `skills/`:

```json
{
  "skills": ["engineering/codebase-design", "engineering/tdd"]
}
```

Это фрагмент роли; остальные поля (`agent`, `instructions`, `tools` и т. д.)
остаются обязательными по существующей схеме. Отсутствие `skills` или `[]`
означает отсутствие дополнительных навыков. Абсолютные пути, `..`, повторы,
символические ссылки и каталоги без непустого `SKILL.md` отклоняются.

При старте HTTP worker проверяет выбранные `SKILL.md` и передаёт модели
имена и описания навыков роли. Модель сама решает, какие инструкции нужны
для задачи. Она читает их через `read_skill` независимо от наличия `bash`
и настроек делегирования. Например, для проверки PR можно открыть навык,
а затем выбрать нужный справочник из списка в конце ответа.

При подготовке финального отчёта и исправлении его формата инструменты
недоступны. AX передаёт имена инструментов из последнего рабочего запроса
и уже прочитанные страницы как справочный материал. Они не подтверждают
выполнение команд. При нехватке места приоритет получают результаты работы.
Каталог навыков остаётся в сохранённой истории для продолжения задачи.

```json
{"name":"engineering/ax-workflow"}
```

```json
{"name":"engineering/ax-workflow","path":"pull-requests.md"}
```

Независимые справочники можно запросить за один раунд. Для длинного текста
инструмент возвращает следующую позицию `offset` в символах. Размер страницы
задаёт `limits.tool_output_chars`. Пока страница есть в контексте, повторный
запрос возвращает напоминание использовать уже полученный текст.

Инструмент читает только Markdown внутри выбранного навыка. Зависимости из
других каталогов нужно включать в роль явно. Для навыка с
`disable-model-invocation: true` пользователь должен указать имя навыка
в запросе, например `$retro` или `engineering/retro`. Скрипты не исполняются.
CLI без вызовов инструментов получает выбранные документы целиком в префиксе.

`limits.skill_prompt_bytes` в [config/runtime.json](../config/runtime.json)
ограничивает размер начальных инструкций по навыкам и каждого документа.
Превышение вызывает ошибку. Событие `skills_loaded` показывает состав и размер
начальных инструкций. Фактическое чтение проверяйте по результатам `read_skill`.

## Возможности ролей

Навыки не расширяют `tools`, `permissions` или `allowed_roles`. Правила роли
и разрешения пользователя имеют приоритет. Навыки с `disable-model-invocation`
предназначены для явного запроса пользователя. Доступ к трекеру, запуск тестов,
создание файлов и делегирование возможны только при наличии соответствующих
инструментов. У `backend_engineer`, `frontend_engineer` и `qa_engineer` есть
файловые и shell-инструменты для реализации и проверок. `planner` может читать
и писать документы, но не имеет shell. `tech_lead` и `code_reviewer` работают
с предоставленным контекстом и доступными им инструментами; импорт навыка
не добавляет им доступ к workspace другого агента.

## Обновление и запуск

Каталог копируется в `/app/skills` образов API и worker. Путь к локальному клону
автора на хосте контейнерам не нужен.

Пересоберите worker AX:

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"
```

Работающий worker сохраняет снимок инструкций до остановки. Для изменения
списка навыков роли начните новую сессию. При восстановлении старой сессии
список берётся из сохранённого `roleConfig`, а тексты — из образа нового worker.
Старые сессии без `skills` продолжают работать без них.

Для обновления исходников скопируйте целиком нужные каталоги из выбранного
коммита upstream, сохраните лицензию и обновите `upstream.json`. Проверяйте
относительные ссылки и зависимости. Не запускайте входящие скрипты при импорте.
Для локальной проверки импортов (включая `code-simplifier`) и набора навыков planner выполните
`cd "$(git rev-parse --show-toplevel)" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_skill_import tests.test_planner_role`.
