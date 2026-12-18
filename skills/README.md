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
24 ноября 2026 файлы и лицензии сверены с
[`main` mattpocock/skills](https://github.com/mattpocock/skills/commit/abeeaf95660ba9e8b7c753eb38f441ca707a8823) и
[`master` pproenca/dot-skills](https://github.com/pproenca/dot-skills/commit/cf93c57cac89d6fc3e4194686000411567f5caf3).
Содержимое совпало, поэтому сохранены исходные коммиты импорта.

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

Для `planner` выбран набор из десяти навыков. `grill-with-docs` использует
`grilling` и `domain-modeling`, поэтому оба включены в его prompt вместе с
шаблонами словаря и ADR. `to-spec` и `to-tickets` дают спецификацию и задачи с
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

`research` не импортирован: upstream требует фонового агента, а текущий
`delegate_task` ожидает завершения дочерней задачи. Перед подключением нужен
согласованный с этим поведением сценарий исследования.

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

При старте worker проверяет выбранные `SKILL.md`. Все роли с `bash` получают
метаданные и пути к этим файлам независимо от `DISABLE_DELEGATION`. Модель выбирает нужные
навыки по описаниям и читает их перед применением. Если у файла нет описания
в заголовке, worker включает его целиком. Для ролей с `bash` остальные
Markdown-справочники представлены списком абсолютных путей. Агент читает нужный
файл командой `cat -- "<путь из списка>"` через `bash`. Роли без shell получают справочники целиком. Они добавляются к инструкциям роли: для HTTP — в system message,
для CLI — в префикс запроса. Это сохраняет доступ к справочникам у ролей без
файловых инструментов и сокращает постоянный контекст shell-ролей. Скрипты и YAML остаются в образе, но автоматически
не исполняются и не добавляются в prompt.

Лимит суммарного текста навыков, включая заголовки загрузчика, задаёт
`limits.skill_prompt_bytes` в [config/runtime.json](../config/runtime.json).
Превышение вызывает явную ошибку; текст не обрезается. Большие списки увеличивают
контекст каждого запроса к модели. Событие `skills_loaded` в stderr контейнера
показывает список и размер загруженного текста.

Загрузчик не добавляет Skill tool. Ссылки на уже включённые навыки означают
использование текста в контексте. Если зависимого навыка нет в выбранном списке,
нужно добавить его явно. Каталог остальных навыков не загружается автоматически.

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
