# Инструкции runtime

[Интерактивная схема промптов](index.html) показывает, как AX собирает запрос
к модели, когда подключаются навыки и какие шаблоны используются в отдельных
вызовах. Откройте HTML в браузере и выберите сценарий.

Тексты сообщений модели хранятся в обычных Markdown-файлах. Один файл — одно
сообщение или переиспользуемый блок. Правила можно редактировать без Python,
JSON-экранирования и дополнительных библиотек шаблонизации.

| Каталог | Что менять | Основные файлы |
| --- | --- | --- |
| `delegation/` | Протокол вызова, передача контекста и продолжение задачи | [instructions.md](delegation/instructions.md), [handoff.md](delegation/handoff.md), [disabled.md](delegation/disabled.md), [reconcile.md](delegation/reconcile.md) |
| `workflow/` | Область задачи, ограничения, ответственные и состояние выполнения | [task_contract.md](workflow/task_contract.md), [scope.md](workflow/scope.md), [budget.md](workflow/budget.md), [continuation.md](workflow/continuation.md), [publication_owner.md](workflow/publication_owner.md), [verification_owner.md](workflow/verification_owner.md), [verification_contributor.md](workflow/verification_contributor.md), [ci.md](workflow/ci.md) |
| `review/` | Контракт инструмента для заметок ревьюера | [tool.md](review/tool.md) |
| `reporting/` | Финальный ответ, требования к evidence, исправление формата | [result_contract.md](reporting/result_contract.md), [final.md](reporting/final.md), [repair.md](reporting/repair.md), [output_read_failure.md](reporting/output_read_failure.md), [short_result.md](reporting/short_result.md) |
| `memory/` | Использование исторической памяти и извлечение новых записей | [lifecycle.md](memory/lifecycle.md), [extract.md](memory/extract.md), [curation.md](memory/curation.md), [cleanup.md](memory/cleanup.md), [limitations.md](memory/limitations.md) |
| `harness2/` | Выбор глубины, планирование, сравнение и выводы | [depth.md](harness2/depth.md), [experience.md](harness2/experience.md), [planning.md](harness2/planning.md), [improver.md](harness2/improver.md), [selection.md](harness2/selection.md), [probe.md](harness2/probe.md) |
| `skills/` | Общие правила использования подключённых skills | [catalog.md](skills/catalog.md), [references.md](skills/references.md) |
| `tools/` | Состояние рабочей копии, результаты осмотра и доступность инструментов | [repository_context.md](tools/repository_context.md), [inspection_progress.md](tools/inspection_progress.md), [unavailable.md](tools/unavailable.md) |
| `holmes/` | Диагностика AX и финальный отчёт Holmes | [diagnosis.md](holmes/diagnosis.md), [final_report.md](holmes/final_report.md) |

Инструкции конкретной роли по-прежнему находятся в `config/roles/<role>.json`.
Числовые лимиты и разрешения по-прежнему применяются настройками runtime/ролей
и проверками Python. Python подставляет значения в шаблоны, проверяет
результаты и сохраняет контрольные точки. Pi ведёт диалог, добавляет
инструкции текущего раунда и задаёт порядок вызовов инструментов.
Изменение текста не меняет разрешения инструментов,
схему JSON-ответа или условие остановки цикла. Технические описания аргументов
инструментов и диагностические сообщения остаются рядом с кодом их проверки.
В финальном ответе инструменты уже недоступны: планы продолжения остаются
в `remaining_work`. Для заблокированного дочернего задания runtime возвращает
его причины, evidence и остаток работ без добавления обещаний модели начать
новое действие. Утверждение о продолжении требует результата реального вызова.

## Подстановки

Поддерживаются только именованные маркеры `{{name}}`, например:

```markdown
You are {{role}}.
```

Имена чувствительны к регистру и должны совпадать с аргументами в месте вызова
`render_prompt()`. Выражения, условия, циклы и включение файлов не поддерживаются.
Обычные JSON-скобки не требуют экранирования. Подставленный пользовательский текст
не обрабатывается повторно как шаблон.

| Шаблон | Параметры |
| --- | --- |
| `delegation/instructions` | `role` |
| `delegation/handoff` | `handoff`, `context` |
| [workflow/github_run](workflow/github_run.md) | `url` — адрес открытого Issue или PR из подписанного события |
| [workflow/github_check](workflow/github_check.md) | `url`, `event`, `source`, `sha` — PR, тип события, номер запуска или комментария и SHA для диагностики |
| `workflow/publication_owner` | `owner`, `session_id` |
| `workflow/verification_owner`, `workflow/verification_contributor` | `owner` |
| `workflow/dependency_results` | `results` — JSON результатов зависимостей |
| `workflow/closed_pr` | `state` и `revision` — состояние закрытого PR и проверяемый SHA |
| `workflow/budget` | `budget` — JSON серверного остатка времени и состояния проверки |
| `workflow/continuation` | `unchanged`, `limit` — число ходов без новых данных и лимит таких ходов |
| `workflow/child_checks` | `checks` — результаты команд в дочерних сессиях с SHA и сводкой тестов |
| `workflow/published_pr` | `observation` — HEAD и результат чтения проверок PR после push |
| `workflow/scope` | `scope` — JSON исходных пользовательских требований, назначения роли и новых сообщений пользователя |
| `reporting/result_contract` | `artifact_count_limit`, `artifact_byte_limit` (UTF-8-текст), `artifact_total_byte_limit` (все исходные байты) |
| `reporting/final` | `result_contract` |
| [reporting/runtime_evals](reporting/runtime_evals.md) | `observations` — показатели, индекс разделов, задачи Holmes и непроверенные выводы прошлого хода оператора |
| `reporting/repair` | `reason`, `result_contract` |
| `memory/extract` | `max_memories` |
| `harness2/planning` | `tools` — доступные при выполнении инструменты |
| `harness2/improver` | `comparison` |
| `harness2/selection` | `subject` |
| `tools/repository_context` | `context` |
| [`tools/checkout_unavailable`](tools/checkout_unavailable.md) | `error` — причина сбоя проверки рабочей копии PR |
| [`tools/pr_checkout`](tools/pr_checkout.md) | `checkout` — путь и SHA на момент подготовки PR |

Остальные файлы не содержат параметров. Отсутствующий или пустой файл, пропущенный
параметр и лишний аргумент вызывают явную ошибку; встроенной запасной копии текста нет.
Пробельные символы по краям файла удаляются, внутреннее Markdown-форматирование сохраняется.

[Контракт задания](workflow/task_contract.md) задаёт общий формат ответа.
AX добавляет [правила уточнения](workflow/task_clarification.md), только когда
сессия поддерживает вопросы. Для указанных PR и имён файлов AX независимо
подключает [критерии PR](workflow/task_pr.md) и [условия экспорта](workflow/task_artifacts.md).
При наличии обоих видов ресурсов модель получает оба блока и сама определяет требования.

Агент выбирает [руководство по публикации](../../skills/engineering/ax-workflow/pull-requests.md)
через `read_skill`. AX передаёт дочерним агентам исходные запросы и ограничения
пользователя независимо от выбора навыка.

Для работы с PR и публикации ветки действует одно [правило CI](workflow/ci.md).
Агент отслеживает запущенные проверки. Перед повторным запуском или его
делегированием он проверяет полномочия и указывает, что изменилось после сбоя.
При внешнем сбое агент сверяет [сведения об инциденте](../../skills/engineering/ax-workflow/pull-requests.md).
Если восстановление не подтверждено, он завершает независимую работу и
сообщает об условии продолжения. Решение принимает модель.
[Наблюдение после push](workflow/published_pr.md) содержит текущий SHA и статус
проверок. [Правило push](workflow/push_policy.md) описывает согласование в терминале.
Модель выбирает исполнителя и способ проверки. Ревьюер сам решает, когда
сохранить заметки. Если результат инструмента выпал из истории, AX возвращает
последние заметки с пометкой `unverified_review_checkpoint`.

При формировании финального ответа без инструментов AX передаёт
[контракт результата](reporting/result_contract.md) один раз в системном сообщении.
В копии истории для отчёта AX пропускает повтор контракта и каталог навыков.
Исходная история, пользовательские сообщения и доказательства выполнения сохраняются.

Подробные сценарии [проверки PR](../../skills/engineering/ax-workflow/pull-requests.md),
[проверки в браузере](../../skills/engineering/ax-workflow/browser.md)
и [диагностики](../../skills/engineering/ax-workflow/inspection.md) доступны через
`read_skill`. Новые рабочие инструкции добавляйте в [навыки](../../skills/README.md).
В шаблонах оставляйте протоколы AX, обязательные ограничения и данные текущего шага.

## Проверка и применение

Модель выбирает план, навыки и исполнителей. Список разрешённых ролей AX
передаёт в схеме `delegate_task`. Модели доступны условия [проверки результата](workflow/verification_owner.md).
Подробные рекомендации по [выбору проверок](../../skills/engineering/ax-workflow/verification.md)
и [публикации ревью](../../skills/engineering/ax-workflow/review.md) агент читает по необходимости.
Пути `.tool-results` относятся к рабочей папке конкретного исполнителя.

```bash
cd "$(git rev-parse --show-toplevel)" && python3 -m pytest -q tests/test_prompts.py
bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"
```

Шаблоны включены в образы worker и API. После редактирования пересоберите локальный
runtime и начните новую задачу. Сохранённые сессии могут содержать старые сообщения
и результаты Harness2; перенос не переписывает их историю.

Holmes получает тексты в `settings.json` существующего ConfigMap при подготовке
нового исследования. Его внешний образ менять не нужно. Если исследование
запускается через API, сначала пересоберите локальный API командой выше.

`tests/fixtures/prompt_baseline.json` фиксирует тексты до переноса, игнорируя
различия в пробелах и переносах строк. При намеренном изменении политики обновляйте
соответствующую контрольную сумму вместе с проверками нового поведения; не
перегенерируйте весь baseline только ради зелёного теста.
