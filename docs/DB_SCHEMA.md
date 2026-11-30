# Схема базы данных

База - **SQLite**, один файл `oee.sqlite3`. Схема создаётся при запуске из [`app/db.py`](../app/db.py)
(константа `SCHEMA`), поэтому описание ниже и код всегда совпадают.

Таблицы делятся на две группы:

| Группа | Таблицы | Откуда данные |
|---|---|---|
| **Данные цеха** - повторяют выгрузки CSV из кейса | `shifts`, `planned_breaks`, `states`, `messages`, `notes`, `quality`, `cycles` | импорт CSV (`app/importer.py`) или события станка/эмулятора (`app/live.py`) |
| **Данные системы** | `stop_analysis`, `stop_decisions` | вывод ИИ (`app/analysis.py`) и решения мастера (`POST /api/stops/{id}/decision`) |

Итоговые метрики (OEE, недовыпуск, простой по причинам) **в базе не хранятся**: они каждый раз
считаются из этих таблиц в [`app/oee.py`](../app/oee.py) и [`app/reports.py`](../app/reports.py).
Поэтому после решения мастера или загрузки новых данных цифры сразу актуальны.

## Диаграмма связей

```mermaid
erDiagram
    shifts ||--o{ planned_breaks : "перерывы смены"
    shifts ||--o{ states         : "журнал состояний"
    shifts ||--o{ messages       : "сообщения станка"
    shifts ||--o{ notes          : "заметки мастера"
    shifts ||--o| quality        : "сводка ОТК"
    shifts ||--o{ cycles         : "циклы"
    states ||--o| stop_analysis  : "вывод ИИ по STOP"
    states ||--o{ stop_decisions : "решения мастера по STOP"

    shifts {
        TEXT shift_id PK
        TEXT machine_id
        TEXT product
        TEXT start
        TEXT end
        INTEGER planned_seconds
        REAL ideal_cycle_s
        INTEGER active_cavities
        INTEGER target_good
        TEXT source "csv | live"
    }
    planned_breaks {
        INTEGER id PK
        TEXT machine_id
        TEXT shift_id FK
        TEXT start
        TEXT end
    }
    states {
        TEXT record_id PK
        TEXT machine_id
        TEXT shift_id FK
        TEXT start
        TEXT end "NULL пока длится"
        TEXT state "RUN | STOP | BREAK | NO_SIGNAL"
    }
    messages {
        TEXT record_id PK
        TEXT machine_id
        TEXT shift_id FK
        TEXT time
        TEXT message
    }
    notes {
        TEXT record_id PK
        TEXT machine_id
        TEXT shift_id FK
        TEXT start
        TEXT end
        TEXT comment
    }
    quality {
        TEXT shift_id PK, FK
        TEXT machine_id
        TEXT scope "whole_shift | observed_cycles_only"
        INTEGER produced
        INTEGER rejected
    }
    cycles {
        TEXT shift_id PK, FK
        INTEGER cycle_no PK
        TEXT machine_id
        TEXT end
        REAL duration_s
        INTEGER produced
    }
    stop_analysis {
        TEXT stop_record_id PK, FK
        TEXT shift_id
        TEXT ai_category
        REAL ai_confidence
        INTEGER needs_clarification
        TEXT explanation
        TEXT details_json
        TEXT model_version
        TEXT analyzed_at
    }
    stop_decisions {
        INTEGER id PK
        TEXT stop_record_id FK
        TEXT shift_id
        TEXT category
        TEXT decided_by "мастер | администратор"
        TEXT comment
        TEXT decided_at
    }
```

## Таблицы

Время везде хранится строкой ISO 8601 с часовым поясом (`2026-11-01T09:40:00+05:00`).
Интервалы - полуоткрытые: начало входит, конец нет.

### Данные цеха

**`shifts`** - сменное задание (вносит плановик или мастер).

| Поле | Тип | Смысл |
|---|---|---|
| `shift_id` | TEXT, PK | номер смены (`S01`) |
| `machine_id` | TEXT | станок (`TPA-01`) |
| `product` | TEXT | изделие |
| `start`, `end` | TEXT | границы смены |
| `planned_seconds` | INTEGER | плановое время работы, перерыв уже вычтен (S01: 27 000) |
| `ideal_cycle_s` | REAL | идеальная длительность цикла, с (S01: 30) |
| `active_cavities` | INTEGER | активных гнёзд в форме = изделий за цикл (S01: 2) |
| `target_good` | INTEGER | план годных изделий (S01: 1 500) |
| `source` | TEXT | `csv` - загружено из файла, `live` - пришло от станка/эмулятора |

**`planned_breaks`** - согласованные перерывы. `shift_id` → `shifts`. Уникальность: (`shift_id`, `start`).

**`states`** - журнал состояний станка от системы сбора сигналов.

| Поле | Тип | Смысл |
|---|---|---|
| `record_id` | TEXT, PK | номер записи (`S01-D0`) |
| `shift_id` | TEXT, FK → `shifts` | смена |
| `start`, `end` | TEXT | интервал; `end = NULL`, пока состояние длится (живой поток) |
| `state` | TEXT | `RUN` работа, `STOP` остановка, `BREAK` перерыв, `NO_SIGNAL` нет связи |

**`messages`** - сообщения контроллера (`record_id`, `time`, `message`). `shift_id` → `shifts`.

**`notes`** - заметки мастера (`record_id`, `start`, `end`, `comment`). `shift_id` → `shifts`.

**`quality`** - сводка ОТК, одна строка на смену. `scope`: `whole_shift` - вся смена,
`observed_cycles_only` - только зарегистрированные циклы. Годные = `produced - rejected`.

**`cycles`** - завершённые циклы (`cycle_no`, `end`, `duration_s`, `produced`). PK: (`shift_id`, `cycle_no`).

### Данные системы

**`stop_analysis`** - вывод ИИ по каждой остановке. Одна строка на STOP; при смене модели или
новых записях пересчитывается. Сюда никто не пишет руками.

| Поле | Смысл |
|---|---|
| `stop_record_id` | PK и FK → `states.record_id` (только строки с `state = 'STOP'`) |
| `ai_category` | `breakdown` / `changeover` / `material` / `other` |
| `ai_confidence` | уверенность 0…1 |
| `needs_clarification` | 1 - станок и мастер противоречат друг другу или причины нет: просим уточнить |
| `explanation` | объяснение для мастера |
| `details_json` | выводы по каждому источнику отдельно, ключевые слова, альтернатива |
| `model_version` | версия модели - чтобы понимать, какой моделью сделан вывод |

**`stop_decisions`** - журнал решений мастера. **Только добавление**: старые решения не
перезаписываются, действует последнее (максимальный `id`). Так видно, кто, когда и что менял.

| Поле | Смысл |
|---|---|
| `id` | PK, порядок решений |
| `stop_record_id` | FK → `states.record_id` |
| `category` | выбранная причина |
| `decided_by` | роль: `мастер` или `администратор` |
| `comment`, `decided_at` | комментарий и время решения (UTC) |

## Как из таблиц получается причина остановки

```
решение мастера (последняя строка stop_decisions)
    ↓ если нет
вывод ИИ (stop_analysis), если needs_clarification = 0
    ↓ иначе
«Требует уточнения»
```

Код: `effective_category()` в [`app/oee.py`](../app/oee.py).

## Связи и целостность

- Все таблицы цеха ссылаются на `shifts.shift_id` с `ON DELETE CASCADE`: удаление смены удаляет её данные.
- `stop_analysis` и `stop_decisions` ссылаются на `states.record_id` с `ON DELETE CASCADE`.
- Включён `PRAGMA foreign_keys = ON` и режим журнала `WAL` (чтение не блокируется записью).
- Повторный импорт CSV использует `INSERT … ON CONFLICT DO UPDATE`, а не удаление и вставку,
  поэтому решения мастера при перезагрузке данных **не теряются**.

## Индексы и рост данных

| Индекс | Для чего |
|---|---|
| `ix_shifts_machine (machine_id, start)` | список смен станка по времени |
| `ix_states_shift`, `ix_messages_shift`, `ix_notes_shift` `(machine_id, shift_id, …)` | выборка данных одной смены |
| `ix_analysis_shift (shift_id)` | выводы ИИ по смене |
| `ix_decisions_stop (stop_record_id, id)` | последнее решение по остановке |

Отчёт всегда строится по одной смене, поэтому время ответа не растёт вместе с историей.
Схема переносится на PostgreSQL без изменения логики: типы стандартные, SQL без особенностей SQLite,
кроме `PRAGMA` в начале.
