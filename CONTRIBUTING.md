# Как помочь проекту

## Сообщить о проблеме

[Откройте issue](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/issues/new). Укажите версию Windows, Python, браузер, версию программы, команду и этап, на котором она остановилась. Напишите, что ожидали и что увидели. При ошибке сопоставления можно добавить публичные ссылки на карточки фильма или сериала.

Удалите личные данные из текста ошибки. Не прикладывайте CSV, журналы целиком, снимки аккаунта, коды входа, cookies и содержимое профиля браузера.

## Проверить изменения

Из корня проекта запустите команды по очереди.

```powershell
python -B kinopoisk_imdb.py help
python -B -m unittest -v test_importer
```

Тесты работают на вымышленных данных без входа на сайты. Для проверки взаимодействия с браузером на Windows запустите `python kinopoisk_imdb.py self-test`. Эта команда открывает локальную тестовую страницу.

Для проверки определения владельца профиля на локальной HTML-странице с рекомендациями запустите в PowerShell на Windows с установленным Edge.

```powershell
$env:KP_TEST_BROWSER = 'edge'
python -B -m unittest -v test_importer.ProfileMarkupTests
Remove-Item Env:KP_TEST_BROWSER
```

Для проверки в браузере, который скрипт выбирает автоматически, используйте значение `1` вместо `edge`. Тесты создают отдельный временный профиль.

## Предложить исправление

1. Воспроизведите проблему на вымышленных данных и добавьте тест.
2. Внесите минимальные изменения и запустите тесты.
3. Проверьте, что команды сверки не отправляют оценки и не меняют Watchlist. При потере подтверждения повторный запуск должен сначала прочитать состояние на сайте.
4. В pull request опишите проблему, исправление и проверку. Не включайте данные реальных пользователей.

## Reporting an issue in English

Include your Windows, Python and browser versions, the command, expected behavior and a short redacted error message. Public title links are helpful for matching issues. Never attach full reports, browser profiles, cookies, account screenshots or sign-in codes. Use synthetic fixtures for tests.
