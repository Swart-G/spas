# Локальные инциденты СПАС

Код рассчитан на Linux и Python 3.12+. Зависимости закреплены в `uv.lock`. На Pleada
для проверки использовался `/home/rodip/spas/.venv/bin/python`, загружающий модули из
этого checkout. При наличии подготовленного кэша своё окружение создаётся командой
`uv sync --frozen --offline --extra dev --no-install-project` из корня проекта.

## Повтор запуска и проверка на одном наборе данных

```bash
SPAS_PYTHON=/home/rodip/spas/.venv/bin/python
SPAS_STATE=$(mktemp -d)
spas() { "$SPAS_PYTHON" -m apps.mvp.local --state-dir "$SPAS_STATE" "$@"; }
first=10000000-0000-4000-8000-000000000001
second=10000000-0000-4000-8000-000000000002
uncertain=10000000-0000-4000-8000-000000000003

spas detect --key "$first"
spas show "$first"
spas detect --key "$second"
spas similar stopped
spas --fixture maintenance detect
spas runbook demo-maintenance-hold-v1
spas note "$first" confirmed_recovery
spas search-notes confirmed_recovery
spas audit "$second"
spas --fixture deny detect
spas --fixture transient detect
spas --fixture uncertain detect --key "$uncertain"
spas process "$uncertain"
spas reconcile "$uncertain"
spas metrics
```

Первый инцидент получает `resolved` после положительной Verification. У второго
есть `knowledge_refs` с ID первого. `deny` создаёт квитанцию `denied` и оставляет
симулятор остановленным. `transient` даёт `not_started`, повторную диагностику,
одно перепланирование, одну успешную квитанцию и независимую Verification.
`uncertain` сохраняет `failed` и `reconciliation_required=true`. Повтор старого ID
возвращает этот результат. `reconcile` запрашивает новое read-only наблюдение и
фиксирует сверку оператора. Итог первого действия при этом остаётся неизвестным.

Фикстура `maintenance` показывает те же `stopped` и `unavailable`, что и обычная
остановка. Свежая запись об удержании на обслуживании определяет другую причину.
Аудит содержит предыдущие ID в `conflicting_source_ids`, инструкцию
`demo-maintenance-hold-v1` и пустой реестр действий. Результат закрывается как
`failed` с отрицательной Verification.

В CLI без `--url` каждый процесс создаёт новый экземпляр симулятора и открывает
существующий журнал. Сетевой режим держит один экземпляр до завершения процесса.
Для фонового обнаружения в нём задайте `serve --poll-seconds 2`. В Compose тот же
интервал задаёт `SPAS_DETECT_INTERVAL`. Нулевой интервал оставляет `detect` по запросу.

## API и изолированный Compose

| Операция | Local API | CLI |
| --- | --- | --- |
| Обнаружение остановленного `demo-service` и запуск цикла | `POST /incidents/detect` | `detect` |
| Создание, списки и карточка | `POST /incidents`, `GET /incidents`, `GET /incidents/{id}` | `create`, `list`, `show ID` |
| Возобновление готового этапа | `POST /incidents/{id}/process` | `process ID` |
| Аудит и сверка неизвестного результата | `GET /incidents/{id}/audit`, `POST /incidents/{id}/reconcile` | `audit ID`, `reconcile ID` |
| Похожие подтверждённые кейсы и инструкции | `GET /knowledge/search?symptom=stopped`, `GET /knowledge/runbooks/{instruction_id}` | `similar stopped`, `runbook [ID]` |
| Безопасные заметки | `POST /incidents/{id}/notes`, `GET /incidents/{id}/notes`, `GET /knowledge/notes?observation=confirmed_recovery` | `note ID confirmed_recovery`, `notes ID`, `search-notes confirmed_recovery` |
| Инженерные метрики | `GET /incident-metrics` | `metrics` |

Ключ `Idempotency-Key` — UUID. Для `create` и `detect` он становится публичным ID
инцидента. Для `note` он связывается с одним инцидентом и одним значением заметки.
Повтор с тем же ключом возвращает сохранённую запись. Поля `title` и `description`
совместимы со старым запросом. В режиме с журналом они заменяются на описание
синтетической фикстуры. Заметки используют четыре типизированные метки без
произвольного текста. SQLite хранит только структурированные наблюдения,
коды решений, корреляционные ID, статус Verification и ссылки на знания.

## Интерфейс Knowledge для Diagnostic

Снимок источников передаётся по существующему A2A-запросу из SQLite Orchestrator.
Он содержит до трёх ранее подтверждённых восстановлений симулятора и исключает
текущий инцидент. В DIAGNOSIS сначала проверяются свежесть и согласованность трёх
наблюдений. Затем Diagnostic вызывает две ограниченные read-only операции.

| Операция | Область поиска и результат |
| --- | --- |
| `search_verified_incidents` | Принимает типизированный снимок и сопоставляет записи с уже установленной причиной. Возвращает ID совместимых инцидентов и отдельно ID случаев с тем же симптомом и несовместимой причиной. |
| `search_allowed_instructions` | Ищет по причине в явном локальном каталоге `demo-service-v1` и `demo-maintenance-hold-v1`. |

Имена операций и ID источников входят в `knowledge_evidence` ответа Diagnostic
и в `diagnostic_knowledge` аудита, где результат привязан к `message_id`. Worker
получает только совместимые ссылки. Verification читает текущее состояние через
MCP. Код Safety и её входы прежние. Diagnostic использует переданный снимок и
встроенный каталог без доступа к файлу SQLite, обхода каталогов и новых сетевых
соединений. Файлы с эталонными результатами тестов отсутствуют среди источников.

`local serve` слушает `127.0.0.1`. Для Compose выберите своё имя проекта, тег
образа и свободный локальный порт, чтобы не пересекаться с другими запусками.
Подготовьте отдельный `.env.mvp` по примеру из `config/` с четырьмя локальными
случайными значениями, `PLANNER_MODE=stub`, `SPAS_LOCAL_PORT=18010` и
`SPAS_MVP_IMAGE=spas-complete:local`. Пример команд для этого проекта:

```bash
docker compose -p spas-complete-local --env-file .env.mvp -f compose.mvp.yaml config --quiet
docker compose -p spas-complete-local --env-file .env.mvp -f compose.mvp.yaml up --build -d --wait
python -m apps.mvp.local --url http://127.0.0.1:18010 detect
docker compose -p spas-complete-local --env-file .env.mvp -f compose.mvp.yaml down
```

Для SQLite используются два отдельных постоянных тома с непривилегированным
пользователем. Обычный `down` их сохраняет. В режиме CLI общий локальный файл
даёт вывод обеих частей аудита. В Compose API Orchestrator показывает свои события
и полученные квитанции с ID Executor, полный реестр Executor лежит в его томе.
У агентов нет доступа к Docker socket, shell или реальным сервисам.

Опциональный режим `--advisor review` отправляет разрешённое правилами действие на
согласование и оставляет симулятор без изменения. `--advisor local-model` принимает
`--advisor-url http://127.0.0.1:ПОРТ` и `--advisor-model ИМЯ`. Он передаёт модели
только описание закрытой синтетической операции и ожидает структурированное
решение. Правила всегда идут первыми. Ошибка связи, неполное или неверное решение
останавливают выполнение. Контракт проверен через синтетический HTTP-ответ.
Живой локальный чекпойнт для этой проверки не использовался.

## Соответствие исходному плану

| Исходная задача | Реализация | Как проверено |
| --- | --- | --- |
| Обнаружение и полный цикл A2A | Детектор, HTTP Orchestrator, Diagnostic, Worker, Executor MCP и повторное независимое наблюдение. | `test_periodic_detector_runs_pipeline_without_post` и `test_durable_pipeline_over_separate_http_processes`. |
| Сохранение после инцидента и восстановление процесса | Миграция SQLite `user_version=1`, снимки до отправки действия, типизированные события, постоянный реестр попыток. | `test_restart_and_retrieve_prior_verified_repair`, реальное завершение дочернего процесса в `test_killed_after_action_but_before_worker_reply`. |
| Memory и Knowledge | Diagnostic вызывает именованные операции поиска подтверждённых инцидентов и локальных инструкций. Worker использует подходящие UUID при планировании. | Два отдельных процесса в `test_restart_and_retrieve_prior_verified_repair`, отрицательный контроль с удержанием на обслуживании и проверка входа Worker. |
| RePlanning после штатной неудачи | Одна новая диагностика и одна новая попытка только после `not_started` от Executor. Неизвестный результат блокирует повторы и новые изменения до сверки. | `test_refusal_pre_action_retry_and_uncertainty`. |
| Safety, совет анализатора и аудит | Правила, необязательный локальный совет модели, фиксированное действие симулятора, роли MCP и привязка квитанции к запросу. | Отказ, review, синтетический адаптер модели и существующие регрессии маршрутизации, Safety и replay. |
| Изоляция, Compose и метрики | Loopback, внутренний Executor, постоянные тома, счётчики статусов и длительности этапов. | Проверка YAML Compose и сквозной тест четырёх отдельных процессов. Контейнерный запуск в этой сессии не выполнялся. |

Первый созвон прямо ставит задачи Memory, RePlanning, Safety и сбора метрик.
Ближайший план уточняет Compose, доверенный `argv` и границы Safety Analyzer.
[Первый созвон](https://app.notion.com/p/3e79f73a0d798046ae02fc195b72f92d),
[план интеграции](https://app.notion.com/p/3f69f73a0d7980898d35d47726deb2c6),
[задача о первом прототипе](https://app.notion.com/p/3f99f73a0d7980eeacf4fb6036bdb077).

Отдельный блок хранения и поиска для Agentic RAG предложен в обсуждении
архитектуры. Текущий срез покрывает проверенные инциденты и явный каталог для
Diagnostic. Расширение каталога и модельный выбор поисковых операций остаются
за пределами этого среза. [Обсуждение блока Knowledge](https://chatgpt.com/c/6ab50aac-b77c-83ed-b2a7-4daf56a16208?messageId=56af8368-94ef-4a51-87f8-974a6a90b00e).

В доступных страницах и локальных ветках не найдено обязательство выпускать центральную панель,
mesh, отдельные мобильный и web-клиенты, IDE-интеграцию или Telegram. Первый созвон
упоминает VS Code как инструмент команды. На этой версии просмотр, поиск и аудит
доступны в API/CLI. Сравнение моделей и заявленная экономия требуют отдельной живой
парной серии. Тестовые длительности и счётчики такой серии не заменяют.
