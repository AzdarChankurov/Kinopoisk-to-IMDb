![Kinopoisk to IMDb](cover.svg)

# Transfer Kinopoisk ratings and watchlists to IMDb

[Русский](README.md) · [Download ZIP](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/archive/refs/heads/main.zip) · [Releases](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/releases) · [Issues](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/issues) · [License](LICENSE)

This Windows tool copies movie and TV series ratings and the **Буду смотреть** list from your Kinopoisk profile to your IMDb account. You sign in through the websites in a separate browser window. The console prompts are in Russian and the commands are in English.

| Source | Destination | Preview only | Import |
|---|---|---|---|
| Personal scores from 1 to 10 | Your Ratings | `check-ratings` | `import-ratings` |
| Буду смотреть | Watchlist | `check-watchlist` | `import-watchlist` |

Existing IMDb ratings are preserved. Different scores appear in the report. Titles marked as watched without a score are skipped during ratings import. No changes are made to Kinopoisk.

## Quick start

1. Install [Python 3.10+](https://www.python.org/downloads/windows/) on Windows 10 or 11. You also need Chrome or Edge. No pip packages, extensions or API keys are required.
2. [Download the ZIP](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/archive/refs/heads/main.zip), extract it and open **START.bat**.
3. Enter `check-watchlist` to preview matches without writing to IMDb.
4. Sign in to Yandex in the new browser window. Use your avatar to open your Kinopoisk profile. Type `ready` in the console.
5. When IMDb opens, sign in, set the interface language to **English** and enter `ready`. Review the CSV at the path printed in the console. Close the CSV before running another command.
6. Set the destination list to **Private**. Run `import-watchlist --limit 1` for one new title. Verify the two profile links and enter `start`. If prompted to verify privacy manually, enter `private` only after checking the setting.
7. Run `import-watchlist` without the limit to finish. Use the ratings commands separately. Your Ratings and Watchlist have independent privacy settings.

## Commands and recovery

- `help` shows available commands. `self-test` tests the browser locally.
- `reports` prints the reports directory. Preview reports and import progress are stored separately.
- `profile second` selects a separate local browser profile. Use `profile default` to switch back.
- Press **Q** in the console to stop between entries. During a pause, type `resume` to continue or `back` to return to the menu. Use `exit` to quit.
- Repeat an import to continue. Use `--rescan` to recheck previously confirmed entries.
- Use `match <numeric Kinopoisk title ID> <IMDb tt ID>` to correct a missing match, then run a preview again. Use `match <numeric Kinopoisk title ID> clear` to remove that mapping.

## Terminal examples

```powershell
python kinopoisk_imdb.py check-ratings
python kinopoisk_imdb.py import-ratings --limit 1
python kinopoisk_imdb.py --profile second check-watchlist --no-catalog
```

## Privacy and limitations

Local browser sessions, reports and overrides live under `%LOCALAPPDATA%\KinopoiskIMDb`. Keep this directory private. On shared computers, use separate Windows accounts. Enter credentials only on the websites and avoid changing accounts during a run.

The tool requests a general ID table from Wikidata without sending your library. Use `--no-catalog` to disable the table. Fallback searches send individual titles to IMDb. Review uncertain matches and check for remakes, different release years and TV adaptations.

This independent project relies on the visible interfaces of both services. Site changes can interrupt a transfer. See the [contribution guide](CONTRIBUTING.md) to report an issue or run the offline tests.

## License

This project is licensed under the [GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`).
