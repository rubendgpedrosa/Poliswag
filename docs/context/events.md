# Events: storage, delivery, repair

### Event timezone repair (2026-09-26)

`event.start` / `event.end` store Lisbon wall time. ScrapedDuck timestamps without an offset already represent local time; timestamps with `Z` or an explicit offset must be converted with `ZoneInfo("Europe/Lisbon")` before formatting. `Utility.format_datetime_string` now does this, with summer/winter and DST transition tests. Host and database remain UTC; Poliswag's process uses Europe/Lisbon.

Production repair converted 10 current/upcoming rows in place, preserving notification markers, and edited three existing CONVIVIO posts (Brisbane, Marseille/Munich, Lisbon). The backup of the original rows/messages (`logs/event-timezone-backup-20260926095958.json`) was deleted on 2026-11-09, once the repair had held for six weeks. `scripts/repair_event_timezone.py` is the one-off repair tool (preview by default, `--apply` writes); stop the bot while applying. Historical rows were left untouched. The website now compares against an explicitly formatted Lisbon clock (`apps/landing/lib/events.ts`), reads DATETIME values as strings, and serializes real UTC instants.


### Ended-event shiny statistics (2026-10-15)

Species-focused ended-event summaries (Community Day and Spotlight Hour) also read Golbat's `pokemon_shiny_stats` table. They show scanner-wide shiny and encounter totals for the complete calendar day(s), not an exact event-hour count: the table has daily rows and no event-window timestamps. The summary labels this provenance and keeps the existing outside-event-hours caveat; raid summaries do not claim shiny counts because no equivalent raid-period shiny aggregate is available.

### Event images (2026-11-08)

"Novos eventos" and "Eventos que terminaram" send one image per event, each in its own message as the embeds were, so Discord shows every one full width; the first message carries the post's title ("**Eventos que terminaram**"). Each image is one bare 520px panel (`build_board_view` without a heading: no frame or wordmark) with the event's ScrapedDuck game image as the banner and its name. Several images in one message would show as a cramped grid, and three panels side by side made a 1600px-wide image a phone shrank until nothing read. The framed multi-panel board (wordmark, brand art from `templates/brand-header-400.png`) stays for posts that want one image.

- **New events** (`EventNotices._started_panel`, `modules/event_notices.py`): when it runs (`Horário 14:00 – 17:00` for one day, `Até Ter 01/12 · 22:00` otherwise) and for how long, then from ScrapedDuck's extraData the raid bosses, Community Day spawns or Spotlight Pokémon as tiles (gold dot: can be shiny in the game) and the bonuses (five, then "+N bónus").
- **Ended events** (`EventNotices._ended_panel`): the `StatCard` from `EventStats` (hero figure, badge, 100IV/0IV chips, an ember bar per scan area), or when it ended for types without stats. Shiny counts appear only while `SHINY_ALERTS_ENABLED` is on: with shiny detection off the scanner sees none.

`ImageGenerator.generate_stat_board` inlines banners and icons as data URIs (icons cropped on alpha and scaled to a fixed square, so small sources fill their tile) and renders `templates/stat-card.html` at 2x with wkhtmltoimage. Colours are the site's tokens (`packages/ui/src/tokens.css`): ember is the main colour, never blue; gold marks rewards (bonuses, shinies). If any image of a post fails to render, the whole post goes out as the old text embeds. Any other post can reuse the board by filling `StatCard`s.

### Weekly calendar image (2026-11-08)

Monday's "Eventos da semana" is one PNG (`modules/week_board.py`, `templates/week-board.html`), phone first: a single 482px column that Discord shows near full width on a phone (a seven-column grid was unreadable there). The site's page header (title, "PoGoLeiria · dd/mm – dd/mm", hairline, the brand mark cropped in the corner), then "A decorrer" (soonest to end first, six shown and the rest counted), then only the days with something new ("Hoje · 09/11" in ember). Every event is a row: game image, type, name (two lines), and until when or its hours. GO Battle League stays out, as in the text version. Types come from `event_type` (`_type_label`), since the weekly query has no ScrapedDuck heading. If the image doesn't render, the text calendar is sent. Both boards share `templates/_board-base.css` (tokens, type, frame, headers) through a Jinja include.

### Weekly and error digests: post-send acknowledgment

`EventNotices.send_weekly_digest` / `Scheduled._check_weekly_digest` (Monday 09:00 calendar) and `Scheduled._check_daily_error_digest` (daily owner DM) persist their dedup markers only after Discord accepts. A quiet week (no events after filtering) or a truly unconfigured channel (id `0`), and a quiet error day or missing recipient, also advance the marker so neither retries every tick. A transport failure — including a configured `CONVIVIO_CHANNEL_ID` whose object is still missing after `fetch_channel` recovery (`Forbidden`/`NotFound`/`HTTPException` re-raised and logged) or a `fetch_user` failure — leaves the marker unset, so the next 60 s tick retries (bounded, no tight loop). `Poliswag.get_channels()` resolves each channel independently for the same reason: one failed lookup clears only that attribute to `None`, logs which channel failed, and still attempts the rest.

The weekly calendar is chunked at line boundaries within Discord's 4096-char description / 6000-char per-message embed limits (`_split_weekly_description`; over-long single lines are hard-split), with `AllowedMentions.none()` on every send, so no entry is dropped or truncated. The error digest sends at most the first 10 entries (`description[:4000]`) with the remainder counted. Discord acceptance and the DB marker are never atomic: a crash between two weekly batches, or between the last send and the marker write, may resend an earlier batch or the whole digest on retry (partial-batch duplicates). The lure presence line follows the same post-success rule: `_update_lure_status` caches the count only after `change_presence` succeeds, so a transport failure retries next tick.

### Event delivery and regression coverage (2026-09-26)

- Event selection is read-only. `EventNotices.send_change_notifications(..., acknowledge=True)` marks each successfully sent batch afterward; manual `!testevent` previews never mark delivery. Failed batches remain eligible on the next tick/restart. Plain ended-event lines split at Discord's message limit instead of being truncated. Acceptance by Discord and the subsequent DB marker cannot be atomic: a crash/DB failure between them can still repeat a delivered batch.
- Active intervals are start-inclusive and end-exclusive. Exact end-minute previews remain inclusive at the minute's lower boundary.
- Feed `eventID` identifies a reschedule/rename, preserving the existing row's notification markers. End-only changes update on upsert. Distinct IDs with the same name remain distinct rows.
- The repair tool now journals each edit, supports `--resume <journal>` after a committed DB repair, re-reads before editing, retries bounded rate limits, records deleted messages, and never replaces a missing message with a new post. New journal filenames are unique. Old pre-journal backups remain evidence for manual recovery, not resumable journals.
- Tests: `pytest tests/modules/test_utility.py tests/modules/test_event_manager.py tests/modules/test_event_notices.py tests/cogs/test_scheduled.py tests/scripts/test_repair_event_timezone.py -q --no-cov`. `python3 scripts/test_events_mariadb.py` on the host creates/removes an isolated UTC MariaDB and runs the bot lifecycle plus sibling landing event-query tests; no production DB settings are used. It is run by hand on the host and is not part of CI (pytest does not collect it).

### Further event audit (2026-09-26)

- Empty/malformed feeds and reversed intervals fail before writes; incomplete named placeholders retain their stored schedule. Failed fetches/storage do not start the 15-minute success cache. Future-row cleanup runs only after successful ingestion and uses exact row keys plus source IDs, so cancelling one recurring-name event cannot remove its sibling.
- Multiple stored revisions with the same `eventID` now reconcile to the current feed row in a single `DatabaseConnector.execute_transaction`: upsert current values, preserve delivery markers, delete obsolete keys. Conflicting same-ID entries in one feed are rejected before writes. The transaction does not retry uncertain commits.
- Live audit found six duplicated source IDs; the current feed reconciled the three future ones (Buddy Trek and Halloween I/II) to 10:00 starts, removing obsolete midnight revisions. Historical IDs absent from the feed were left alone. The pre-deploy snapshot (`logs/event-audit-before-20260926103317.json`, 194 rows) was deleted on 2026-11-09. Lisbon Safari's existing delivery marker was preserved.
- Event batches respect both ten embeds and 6000 combined embed characters, disable mentions, and cap titles at 256 characters. Successful batches alone receive delivery markers.
- Validation for this audit: 238 targeted Python tests, 12 real MariaDB lifecycle/rollback tests and 2 website/MariaDB integration tests; lint and diff checks passed. Live bot restarted and refreshed successfully.

### Scheduler dependencies and ingestion failures

Event checks wait while an event fetch runs. When the fetch fails, they use the
stored calendar (`after_failure`, 2026-12-26), so events are posted while the feed
is down. A fetch that runs past its budget keeps running, without holding unrelated chores. A failed
fetch, invalid feed, storage error or partial ingestion is recorded as a failure
in `!ticks`, and retries on the next pass without advancing the 15-minute cache.
A partial ingestion may have written valid rows, but skips future-row cleanup and
retention pruning; existing rows are retained. A successful cached fetch represents
the last complete ingestion. Shiny alerts are more strict: they
wait until the odds and the availability succeed. Producers wait while their dependent is still running,
and an overrun's completed result is offered to the dependent before another
producer run begins. `!ticks` names the dependency a step is waiting for.
