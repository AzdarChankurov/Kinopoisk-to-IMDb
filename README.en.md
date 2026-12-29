![Kinopoisk to IMDb](cover.svg)

# Transfer Kinopoisk ratings, watch history and watchlists to IMDb

[Русский](README.md) · [Download ZIP](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/archive/refs/heads/main.zip) · [Releases](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/releases) · [Issues](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/issues) · [License](LICENSE)

This Windows tool copies ratings, watched titles and the **Буду смотреть** list from your Kinopoisk profile to IMDb. Sign in through both websites in a separate browser window. Console prompts are in Russian and commands are in English.

| Source | Destination | Preview only | Import |
|---|---|---|---|
| Personal scores from 1 to 10 | Your Ratings | `check-ratings` | `import-ratings` |
| Watched films and TV series, including unrated titles | Your watch history | `check-watched` | `import-watched` |
| Буду смотреть | Watchlist | `check-watchlist` | `import-watchlist` |

Existing IMDb ratings are preserved. Different scores appear in the report. Ratings import skips titles marked as watched without a score. Import and preview commands leave Kinopoisk unchanged. [Optional cleanup](#optional-cleanup) is a separate step.

## What's new in 6.2.3

Suggested profiles no longer trigger a false account mismatch. With an existing table, `scan` opens ratings and viewing history directly and checks the signed-in account. If Kinopoisk redirects to the profile overview, the tool retries once with the same page number and filter.

**Upgrading.** Press Q to stop processing, or enter `back` at a prompt. Type `exit`, extract the [6.2.3 ZIP](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/archive/refs/tags/v6.2.3.zip) into a new folder and run the new `START.bat` under the same Windows account. Sessions, reports and the library table stay in `%LOCALAPPDATA%\KinopoiskIMDb`. Select your previous named profile if applicable, for example `profile second`.

Run `library` to check your saved table. Run `scan` if it is missing or your library has changed. Repeat the same import command in the same profile to resume.

[Changes since 5.0](CHANGELOG.md#english) · [First run](#quick-start)

## Quick start

1. Install [Python 3.10+](https://www.python.org/downloads/windows/) on Windows 10 or 11. You also need Chrome or Edge. No pip packages, extensions or API keys are required.
2. [Download the ZIP](https://github.com/AzdarChankurov/Kinopoisk-to-IMDb/archive/refs/heads/main.zip), extract it and open **START.bat**.
3. Type `scan`. The tool detects an existing session automatically. If sign-in is required, sign in to Yandex and open your own Kinopoisk profile from the avatar. Press Enter in the console if prompted.
4. Review the counts and enter `check-watchlist` for a read-only preview.
5. The tool checks your IMDb session automatically. If prompted, sign in, set the language to **English** and press Enter in the console. Review the CSV at the path printed in the console. Close the CSV before running another command.
6. Set the destination list to **Private**. Run `import-watchlist --limit 1` for one new title. Verify the two profile links and enter `start`. If prompted to verify privacy manually, enter `private` only after checking the setting.
7. Run `import-watchlist` without the limit to finish. Use the ratings commands separately. Your Ratings and Watchlist have independent privacy settings.

## If the browser appears to be waiting

The tool can identify your signed-in account on the profile overview, ratings and viewing history, or watchlist page. You do not need to enter an account ID. If Kinopoisk opens your profile instead of a list, the tool waits briefly and retries the requested page once with the same filter and page number. A second redirect to the profile or a different account stops the scan and leaves your previous table intact.

When a saved table exists, `scan` opens ratings and viewing history directly and checks that you are signed in to the same account. Follow buttons on suggested profiles do not affect this check. If identification fails after a minute, open your profile from the avatar and press Enter in the console. To cancel at a prompt, type `back`. The tool still requires explicit confirmation after building a removal plan. For a read-only check, use `clear-ratings --dry-run --rescan`. Run `reports` to locate the startup log and reports.

## If posters are visible but scan stops

Version 6.1.2 recognizes the **Все** counter in links, buttons and tabs. It checks the open page while it loads without refreshing it. If some poster badges are unclear, the tool checks the separate rating history count and, if necessary, reads up to three title pages without clicking. Unresolved discrepancies leave the last complete snapshot intact.

- Wait before retrying after HTTP 429. If the site shows a verification challenge, complete it on the website. HTTP 403 indicates that access was denied.
- Run `reports` to locate `scan.log`. Share just the last error line with the page numbers and counts. Keep your browser profile and library private.
- After a successful scan, run `library`. Compare the combined section total with **Все**. The **С баллом** figure counts titles with a personal score.

## Save your library once

After upgrading from 5.x, keep your reports and run `scan` once in the same profile. This command reads the combined ratings and watched section, checks the hidden-watched filter when needed and collects the watchlist. A failed scan leaves the previous complete snapshot in place. No IMDb sign-in is needed for this step.

- `library` shows totals, the scan date and the path to `library.csv` without launching a browser. The CSV is a view of `library.json` in the local profile directory. Editing the CSV does not change the queue.
- All `check-*`, `import-*` and `clear-*` commands start from the saved data. They may open individual Kinopoisk pages for original titles or removal checks. Confirmed removals automatically update the local data.
- Run `scan` again to include changes you made on Kinopoisk. Until then, imports use the previously saved scores and lists. Use `profile second` and a separate scan for another account.
- `--rescan` rechecks IMDb using the same snapshot. The standalone `verify-ratings` diagnostic reads all current Kinopoisk scores on request and does not replace the snapshot.

## Kinopoisk to IMDb ID catalog

The 6.2.3 Windows archive includes `wikidata-film-ids.csv` dated 29 December 2026. Extract it alongside `START.bat`. It contains 257,054 public ID pairs from [Wikidata](https://www.wikidata.org/wiki/Wikidata:Copyright) properties [P2603](https://www.wikidata.org/wiki/Property:P2603) and [P345](https://www.wikidata.org/wiki/Property:P345), available under CC0. It contains no personal lists or ratings.

- `catalog` shows the date, number of pairs and coverage of the saved library offline.
- `update-catalog` requests a fresh copy without launching a browser or changing a movie library.
- Regular imports use the newest valid copy from the archive or local profile for 30 days. The `--no-catalog` flag disables both. A failed refresh preserves the previous copy. The parser accepts SPARQL JSON and XML, CSV and TSV. HTTP 429 pauses requests to that provider for the specified interval or 30 minutes if none was given.

An ID mapping is a search hint. It cannot confirm a transfer. By default, cleanup skips an imported title if the local catalog points to a different IMDb ID and shows both IDs for review.

## Faster imports and previews

Starting with 5.5.0, `import-*` and `check-*` use faster lookups by default. To upgrade during a run, press **Q** in the old console and wait for it to stop. If already paused, type `back`. Enter `exit`, extract the update in a new folder, then repeat your command with the same profiles without `--rescan`.

- A second tab looks up the next title while the main tab verifies the current one. Only the main tab makes changes, one at a time. Leave both tabs open and avoid switching tabs during a run.
- Running `check-*` first is optional. When available, the importer can reuse matching IDs from a preview for the same accounts. It still checks the live title and personal status before writing. Use `--rescan` to skip preview matches.
- After five consecutive unmatched titles, the tool checks the profile automatically and continues. Ambiguous titles remain flagged for review. Sign-in issues, challenges and five consecutive read errors still stop the run.
- If Wikidata is unavailable, the tool requests the same table from [QLever](https://qlever.dev/wikidata). If both requests fail, it uses local data and IMDb search. Fast mode waits 30 minutes before retrying the catalog. Use `import-watched --no-catalog` to skip both requests.

Older versions could display a local proxy address such as `127.0.0.1` in the catalog log. Version 6.1.3 shows the original host, whether Python selected a proxy and the HTTP status when available. No port needs to be opened. Browser control uses pipes. The `clear-watched` command skips the catalog entirely.

If the browser struggles with the second tab, use `import-watched --standard` to restore sequential lookup, the previous delays and the normal catalog timeout. Both modes use the same progress report. The speed changes do not apply to `clear-*` or `verify-ratings`.

## Import watched titles

Version 5.4.0 copies the watched flag for a film or an entire series. It leaves ratings and Watchlist bookmarks alone. Viewing dates, repeat counts and episode progress are outside its scope. If you also want to copy scores, start with ratings. [IMDb already counts rated titles as watched](https://help.imdb.com/article/imdb/new-features-updates/mark-as-watched-faq/GR2SD7Y4LZVNHUVH).

1. Run `check-watched` for a read-only preview based on the saved watched flags.
2. Select **Your watch history** from the IMDb account menu. This list has its own privacy setting. If it says **Public**, select **Private** and **Save**. Sort by **Date added**, newest first. The tool must see **Private** before writing.
3. Run `import-watched --limit 1`. Sign in, verify both profiles and type `start`. Existing marks do not count toward the limit. The tool checks the reloaded title page and looks for the new title ID in the history itself before reporting success.
4. Review the result in **Your watch history**, then run `import-watched` without the limit. Avoid clicking **Watched** a second time.

### Delayed watch history updates

In 5.4.1, **ожидает истории** means the reloaded title page shows **Watched**. The importer saves that row, continues to the next title, and checks IDs in batches at the regular account check after 15 processed titles and at the end of the run. The final check can retry after 3 and 9 seconds. A new mark counts toward the limit immediately. Only IDs found in history count as confirmed.

If any rows are still pending, run `import-watched` again with the same profiles. Pending rows get read-only checks even with `--rescan`. If only pending rows remain, the tool skips the `start` prompt. Titles outside the loaded portion of history can remain pending. Use the CSV links to check those manually.

**Upgrading from 5.x.** Keep your reports, run `scan` in the same profile, then repeat `import-watched`. Pending history checks resume without a second click.

Each result is saved in `watched.csv` under `watched/check` or `watched/import`. Use `--rescan` to recheck all current entries. Successful reports supply candidates for `clear-watched`. Cleanup always requires a separate command.

## Optional cleanup

In 6.2.0, all three cleanup commands use the import CSV and log for the same pair of accounts. The tool identifies the IMDb account once and builds the plan locally without looking up each title or downloading Wikidata. Pending, uncertain and failed imports cannot authorize removal.

The plan can include entries already present in IMDb when you imported them. **The import report reflects that point in time.** If your IMDb library changed, add `--rescan` to the cleanup command, including after a preview. With no complete import report and log, the tool announces a fallback to the previous verification method. Review the plan before confirming. There is no automatic undo.

| Command | Removes from Kinopoisk | Requires on IMDb |
|---|---|---|
| `clear-ratings` | Your score | The import report confirms the same score |
| `clear-watched` | The watched flag on titles with no score | The import report confirms Watched |
| `clear-watchlist` | A «Буду смотреть» bookmark | Membership in your Watchlist |

1. Run `clear-ratings --dry-run` or `clear-watchlist --dry-run`. Sign in as for import. Review both links in each proposed row of `plan.csv`. This preview makes no changes.
2. Start small with `clear-ratings --limit 1` or `clear-watchlist --limit 1`. The limit caps the number of proposed removals. Check both profiles and the new plan. Enter the exact phrase printed by the tool, e.g. `clear-ratings 1`. Blank or incorrect input cancels. Repeat without the limit only after verifying the result.
3. Press **Q** to stop between entries. If a click cannot be verified, the tool stops without retrying it. Check the site and `result.csv` before restarting the command.

Titles already on IMDb can qualify. For translated titles and one-year differences, cleanup checks the same ID pair across sources and compares the known IMDb title with the live page. A previous report or a title dictionary alone cannot establish your rating or membership. Editing the plan cannot authorize removal.

### Remove transferred titles from the combined ratings and watched list

Run `clear-watched` even with zero ratings. Keep the same profile, import CSV and log. Resume incomplete imports with `import-watched`. Use `verify-ratings` if scores on the website differ from the snapshot.

With `--rescan` or no complete import log, the tool can also verify candidates from `check-watched` against IMDb. Legacy rating removal records can qualify if the old rating matches in IMDb. Current ratings and watchlist bookmarks are preserved. Removing a watched flag can erase the original viewing date.

1. Optionally preview with `clear-watched --dry-run`. The real command always asks for confirmation.
2. Try `clear-watched --limit 1` and confirm with `clear-watched 1`. Empty input cancels.
3. Run `clear-watched` for the remaining titles. The tool checks the profile, title, empty rating and active watched flag before each click. It reopens each title and verifies the watched counter after the first removal and at the end. An unconfirmed first removal stops the batch. Reports are kept separately in `ratings/watched`.

When running without complete import logs, cached rating and watch checks expire after 24 hours. Import confirmations are historical and have no expiry. Use `--rescan` to ignore the cache and refresh IMDb checks.

Before each removal the tool checks the Kinopoisk account and title. It waits for the account header to load and lets you sign back in if necessary. After an attempted removal it only checks the outcome without toggling the same control again. The message «снято на карточке» refers to a successful read after reloading the title. Final rating and watch removal counts use the separate Kinopoisk counter.

Use `reports` to locate the per-run `cleanup` directory. Keep `backup.json`, `plan.csv` and `result.csv` private. The backup lets you manually reapply scores or bookmarks, but cannot restore their original dates.

### Verify removed ratings

Kinopoisk's **Оценки и просмотры** section includes watched titles with no score. The total may stay the same after a rating is removed. **История оценок** in the old version counts only personal ratings.

During `clear-ratings`, the tool reloads each affected title and checks the independent rating history counter before cleanup, after the first removal and at the end. If the count does not drop as expected, the unconfirmed rows remain in the local table. Use `verify-ratings` for a full check by title ID and `scan` to refresh the snapshot.

Run `verify-ratings` in the same local profile to compare current scores with earlier cleanup reports, including reports from older versions. It saves a separate `verification.csv`, requires only Kinopoisk sign-in and makes no changes. A rating you manually restored will appear as present.

## Commands and recovery

If a previous version is running, press **Q** and wait for it to stop. Extract the update to a new folder. Keep the reports in `%LOCALAPPDATA%\KinopoiskIMDb`, use the same local profile and accounts, run `scan` once when upgrading from 5.x and repeat the command. Each result is saved as it is processed. Version 5.2.0 can recover recent rating checks from 5.1.x when the original log, backup and CSV agree. Entries without reliable timestamps are checked again.

If a title page times out, the tool retries the read once. A second timeout marks that title for review and lets the scan continue. Sign-in failures and access challenges stop the scan. Cleanup always requires fresh confirmation. The `check-*` commands and `clear-watchlist` resume unfinished scans and start fresh after a completed scan.

- `help` shows available commands. `self-test` tests the browser locally.
- `reports` prints the reports directory. Preview reports and import progress are stored separately.
- `profile second` selects a separate local browser profile. Use `profile default` to switch back.
- Press **Q** in the console to stop between entries. During a pause, type `resume` to continue or `back` to return to the menu. Use `exit` to quit.
- Repeat an import to continue. Use `--rescan` to recheck previously confirmed entries.
- Use `match <numeric Kinopoisk title ID> <IMDb tt ID>` to correct a missing match, then run a preview again. Use `match <numeric Kinopoisk title ID> clear` to remove that mapping.

## Missing matches

Version 6.1.0 can use a unique IMDb link near the Kinopoisk heading and transliterations of Russian titles. If search results omit a date, the tool can inspect up to four title pages before deciding.

Use `import-ratings --choose` to resolve the remaining cases. For a read-only IMDb preview, use `check-ratings --choose`. The tool asks for input only when automatic matching fails. Open the correct IMDb title in the same tab and enter `ready`, or paste its IMDb URL or title ID. Check both titles and enter `yes` to save the pair and continue. Press Enter to skip or type `back` to leave. Never click the rating or list buttons yourself.

The tool rechecks the type, year, account and current status. Your selection is saved in the current local profile's `matches.csv`. Use `match <Kinopoisk ID> clear` to forget it. This does not undo a change already made online. `--choose` is available for previews and imports only and disables background lookups.

Previews and imports accept a one-year difference when the title and type match. The tool looks for an ID mapping, searches for original and Russian titles, and can check **Also known as** on IMDb for the same title ID. Multiple matching titles in the search results require review. Cleanup keeps its stricter rules.

To repeat a preview after updating, use `check-watched --rescan`, `check-ratings --rescan` or `check-watchlist --rescan`. These commands check the whole list without changing either account. Review the CSV, then run the corresponding import without `--rescan` to skip confirmed entries.

You can keep verified pairs in an optional UTF-8 file named `title-links.csv` next to `START.bat`. Use the header `ID КП;Название;Год;Тип;ID IMDb;Название IMDb` and separate fields with semicolons. Copy the first four fields from the Kinopoisk report and supply the IMDb title ID and title without the year. Previews and imports for all profiles in this folder can read the file. The tool verifies each IMDb page again. For cleanup, an ID pair needs corroboration from the catalog, an explicit mapping or a successful report for the same accounts. Keep this list private. Conflicting IDs require review and a manual `match` takes priority.

## Terminal examples

```powershell
python kinopoisk_imdb.py scan
python kinopoisk_imdb.py check-ratings
python kinopoisk_imdb.py import-watched --limit 1
python kinopoisk_imdb.py import-ratings --limit 1
python kinopoisk_imdb.py --profile second scan
python kinopoisk_imdb.py --profile second check-watchlist --no-catalog
```

## Privacy and limitations

Local browser sessions, reports and overrides live under `%LOCALAPPDATA%\KinopoiskIMDb`. Keep this directory private. On shared computers, use separate Windows accounts. Enter credentials only on the websites and avoid changing accounts during a run.

The ZIP includes a public ID table. Updates from Wikidata or QLever do not send your library to either service. Use `--no-catalog` to disable the table. Fallback searches send individual titles to IMDb. Review uncertain matches and check for remakes, different release years and TV adaptations.

This independent project relies on the visible interfaces of both services. Site changes can interrupt a transfer. See the [contribution guide](CONTRIBUTING.md) to report an issue or run the offline tests.

## License

This project is licensed under the [GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`).
