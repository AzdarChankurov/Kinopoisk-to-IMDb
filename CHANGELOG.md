# История изменений

[Инструкция и обновление](README.md) · [English](#english)

## 6.2.3 · 29 декабря 2026 года

### Исправления входа и сканирования

- Исправлено ложное сообщение «Открыт другой профиль». Рекомендации «Вы можете их знать» больше не участвуют в проверке владельца. Скрипт проверяет ссылку аккаунта в шапке или доступные владельцу кнопки редактирования.
- При наличии локальной таблицы `scan` сразу открывает «Оценки и просмотры». Если после входа первая страница уже открыта, скрипт использует её без повторной загрузки.
- Если вместо раздела открылся профиль, скрипт ждёт завершения перехода и при необходимости повторяет его один раз. Фильтр и номер страницы сохраняются. При неудаче прежняя полная таблица остаётся доступной.

### Основные изменения с 5.0.0

- **Библиотека.** Команда `scan` сохраняет оценки, просмотры и «Буду смотреть» в одном локальном профиле. Команда `library` показывает сводку и создаёт CSV для просмотра.
- **История IMDb.** Команды `check-watched` и `import-watched` поддерживают фильмы и сериалы без оценки. Переносится отметка просмотра. Даты, повторы и прогресс серий остаются на Кинопоиске. Если IMDb обновляет историю с задержкой, повторный запуск проверяет ожидающие записи без нового нажатия.
- **Поиск.** В комплекте 257 054 пары публичных ID Кинопоиска и IMDb из Wikidata (CC0). Команда `catalog` показывает состояние справочника, `update-catalog` обновляет его, а `match` позволяет исправить соответствие вручную. При ошибке обновления сохраняется рабочая копия.
- **Продолжение работы.** Скрипт сохраняет результаты по мере обработки. Чтобы продолжить, повторите команду в том же профиле. Параметр `--standard` включает последовательный поиск.
- **Очистка.** Команды `clear-ratings`, `clear-watched` и `clear-watchlist` запускаются отдельно. По умолчанию они используют подтверждения из отчётов импорта для той же пары аккаунтов. Если после импорта вы изменяли IMDb, добавьте `--rescan` для новой сверки. Сначала проверьте план с `--dry-run`. Снятие отметок может привести к потере дат просмотра.

## English

### 6.2.3 · 29 December 2026

Suggested accounts no longer trigger a false profile mismatch. With a saved table, `scan` opens ratings and viewing history directly, verifies the account and reuses the first page. If Kinopoisk redirects to the profile overview, the tool retries the original page and filter once. An incomplete scan leaves the previous table intact.

### Highlights since 5.0.0

- Run `scan` once for ratings, viewing history and watchlist. Use `library` to review the saved table and export a CSV.
- Import watched titles even without a rating. Dates, rewatches and episode progress do not transfer. Pending history entries are checked again without a second click.
- Match titles using 257,054 public Wikidata ID pairs (CC0). Inspect the table with `catalog`, refresh it with `update-catalog` and correct individual matches with `match`.
- Resume an interrupted import by repeating the command in the same profile. Use `--standard` for sequential searches.
- Cleanup is optional and uses confirmed import records for the same accounts. Preview with `--dry-run`. If you edited IMDb after import, include `--rescan` when previewing and applying cleanup. Removing watched marks can erase viewing dates.

[Setup, upgrade and command guide](README.en.md)
