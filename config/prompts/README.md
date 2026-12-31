# Инструкции runtime

Тексты сообщений модели хранятся в обычных Markdown-файлах. Один файл — одно
сообщение или переиспользуемый блок. Правила можно редактировать без Python,
JSON-экранирования и дополнительных библиотек шаблонизации.

| Каталог | Что менять | Основные файлы |
| --- | --- | --- |
| `delegation/` | Выбор специалиста, передача контекста, продолжение задачи | [instructions.md](delegation/instructions.md), [handoff.md](delegation/handoff.md), [review_routing.md](delegation/review_routing.md), [selection.md](delegation/selection.md), [disabled.md](delegation/disabled.md), [reconcile.md](delegation/reconcile.md) |
| `workflow/` | Координация и использование общего бюджета реализации и проверок | [task_contract.md](workflow/task_contract.md), [contract_retry.md](workflow/contract_retry.md), [merged_pr.md](workflow/merged_pr.md), [closed_pr.md](workflow/closed_pr.md), [stalled.md](workflow/stalled.md), [coordinator.md](workflow/coordinator.md), [budget.md](workflow/budget.md), [continuation.md](workflow/continuation.md), [repair_turn.md](workflow/repair_turn.md), [saved_results.md](workflow/saved_results.md), [standalone.md](workflow/standalone.md), [publication_owner.md](workflow/publication_owner.md), [verification_owner.md](workflow/verification_owner.md), [verification_contributor.md](workflow/verification_contributor.md), [approved_publication.md](workflow/approved_publication.md), [push_policy.md](workflow/push_policy.md), [dependency_results.md](workflow/dependency_results.md) |
| `review/` | Проверка исходников, публикация, checkpoint и продолжение ревью | [source_and_publication.md](review/source_and_publication.md), [verification.md](review/verification.md), [checkpoint_instructions.md](review/checkpoint_instructions.md), [focus.md](review/focus.md) |
| `reporting/` | Финальный ответ, требования к evidence, исправление формата | [result_contract.md](reporting/result_contract.md), [standalone.md](reporting/standalone.md), [final.md](reporting/final.md), [repair.md](reporting/repair.md), [output_read_failure.md](reporting/output_read_failure.md), [short_result.md](reporting/short_result.md) |
| `memory/` | Использование исторической памяти и извлечение новых записей | [lifecycle.md](memory/lifecycle.md), [extract.md](memory/extract.md), [curation.md](memory/curation.md), [cleanup.md](memory/cleanup.md), [limitations.md](memory/limitations.md) |
| `harness2/` | Планирование, улучшение инструкций и выбор результата | [planning.md](harness2/planning.md), [improver.md](harness2/improver.md), [selection.md](harness2/selection.md), [probe.md](harness2/probe.md) |
| `skills/` | Общие правила использования подключённых skills | [references.md](skills/references.md) |
| `tools/` | Осмотр исходников, документация, контекст репозитория и восстановление после недоступного инструмента | [shell.md](tools/shell.md), [inspection.md](tools/inspection.md), [documentation.md](tools/documentation.md), [repository_context.md](tools/repository_context.md), [unavailable.md](tools/unavailable.md) |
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
{{review_routing}}
```

Имена чувствительны к регистру и должны совпадать с аргументами в месте вызова
`render_prompt()`. Выражения, условия, циклы и включение файлов не поддерживаются.
Обычные JSON-скобки не требуют экранирования. Подставленный пользовательский текст
не обрабатывается повторно как шаблон.

| Шаблон | Параметры |
| --- | --- |
| `delegation/instructions` | `role`, `review_routing` |
| `delegation/handoff` | `handoff`, `context` |
| [workflow/github_run](workflow/github_run.md) | `url` — адрес открытого Issue или PR из подписанного события |
| [workflow/github_check](workflow/github_check.md) | `url`, `event`, `source`, `sha` — PR, тип события, номер запуска или комментария и SHA для диагностики |
| `workflow/publication_owner` | `owner`, `session_id` |
| `workflow/verification_owner`, `workflow/verification_contributor` | `owner` |
| `workflow/dependency_results` | `results` — JSON результатов зависимостей |
| `workflow/closed_pr` | `state` и `revision` — состояние закрытого PR и проверяемый SHA |
| `workflow/budget` | `budget` — JSON серверного остатка времени и состояния проверки |
| `workflow/child_checks` | `checks` — результаты команд в дочерних сессиях с SHA и сводкой тестов |
| `workflow/published_pr` | `observation` — HEAD и результат чтения проверок PR после push |
| `workflow/scope` | `scope` — JSON исходных пользовательских требований, назначения роли и новых сообщений пользователя |
| `reporting/result_contract`, `reporting/standalone` | `artifact_count_limit`, `artifact_byte_limit` (UTF-8-текст), `artifact_total_byte_limit` (все исходные байты) |
| `reporting/final` | `result_contract` |
| [reporting/runtime_evals](reporting/runtime_evals.md) | `observations` — показатели, индекс разделов, задачи Holmes и непроверенные выводы прошлого хода оператора |
| `reporting/repair` | `reason`, `result_contract` |
| `memory/extract` | `max_memories` |
| `harness2/improver` | `comparison` |
| `harness2/selection` | `subject` |
| `tools/shell` | `guide` — путь к справочнику по проверкам в образе worker |
| `tools/repository_context` | `context` |
| [`tools/checkout_unavailable`](tools/checkout_unavailable.md) | `error` — причина сбоя проверки рабочей копии PR |
| [`tools/pr_checkout`](tools/pr_checkout.md) | `checkout` — путь и SHA на момент подготовки PR |

Остальные файлы не содержат параметров. Отсутствующий или пустой файл, пропущенный
параметр и лишний аргумент вызывают явную ошибку; встроенной запасной копии текста нет.
Пробельные символы по краям файла удаляются, внутреннее Markdown-форматирование сохраняется.

Для задачи с критериями PR или опубликованным PR worker добавляет
[подсказки по проверкам и покрытию](workflow/pr_scope.md) перед рабочим запросом.
При доступном `delegate_task` добавляются
[подсказки по координации PR](workflow/pr_coordinator.md).
Для публикации ветки без PR правила наблюдения за CI описаны
в [workflow/push_policy](workflow/push_policy.md).

## Проверка и применение

В новых запусках модель выбирает время для проверок. Шаблоны `workflow/budget`
и `workflow/coordinator` допускают проверку частичного checkpoint с падающими тестами. Текст
`review/verification` требует отрицательный вердикт для непереданных изменений;
такая оценка не заменяет финальную проверку исправленного коммита. Пути
`.tool-results` других работников не разделяются между sandbox.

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
