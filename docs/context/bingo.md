# Community Day Bingo

Community Day Bingo gives each member a unique, repeatable bingo card image for the current Pokémon GO Community Day (3x3 compact or extended with the CP-by-level table, and 3x4 portrait for the December roundup).

## Architecture

- `modules/bingo_models.py`: shared dataclasses for stats, themes, cards, vision readings, verdicts and standings.
- `modules/bingo_stats.py`: WatWowMap raw masterfile parser (`templates/bingo/snapshot.json.gz` + `templates/bingo/supplementary.json`), CP formula, Portuguese/English form resolver and extended stat-profile planner.
- `modules/bingo_cards.py`: pure, seeded card generator (`min_level = 6`, chase tags `XXL`/`XXS` on height clues, alternating multi-form monthly squares, unique December squares with shiny placeholders).
- `modules/bingo_scraper.py`: polite HTTP client (`robots.txt`, per-host delay, disk cache in `data/bingo/http_cache/`) and stdlib `html.parser` scraper for official Pokémon GO Community Day news posts.
- `modules/bingo_icons.py`: UICONS `index.json` lookup with fallback chain (`_f<form>_s` -> `_f<form>` -> `_s` -> base -> `0.png`) and separate type-icon source.
- `modules/bingo_renderer.py`: Pillow renderer in the classic BingoBot layout with European Portuguese labels (`Nív`, `Dia 1`/`Dia 2`, `Mega Evolui`) and the PoGoLeiria footer mark.
- `modules/bingo_vision.py`: async OpenAI-compatible Vision API client (Mistral / Vibe API, default `mistral-5-0-flash`) reading Pokémon pages and storage grids in Portuguese, English or any other language.
- `modules/bingo_judge.py`: conservative deterministic verifier (CP ranges, date order memory, clues, group CP cross-check, same-day glow) and PT-PT standings formatting.
- `modules/bingo_store.py`: MariaDB persistence through `poliswag.db` (migrations `051_add_bingo_tables.sql` and `052_add_bingo_badges_and_checkins.sql`).
- `modules/bingo_service.py`: application service wiring all bingo components without Discord imports.
- `cogs/bingo.py`: `!bingo` and `!bingoadmin` prefix commands, persistent `BingoReviewView` (Approve/Reject buttons in `MOD_CHANNEL` that strip the screenshot attachment on decision) and `AskStaffView`.
- `modules/bingo_http.py`: localhost-only `aiohttp.web` API exposing Bingo state, enrollment, screenshot submission, staff review requests, meetup check-in codes, web moderator review decisions, all-time rankings and PNG card rendering to `pogoleiria.pt`.

## Configuration

| Env var | Purpose |
| --- | --- |
| `BINGO_CHANNEL_ID` | Optional channel for new-theme announcements (with sample card) and winner shoutouts; falls back to `CONVIVIO_CHANNEL_ID`. |
| `BINGO_SEED_SALT` | Salt for deterministic per-member card seeding (default `pogoleiria-bingo`). |
| `BINGO_UICONS_URL` | Default UICONS Pokémon icon repository (default `nileplumb/PkmnHomeIcons` `UICONS_OS`). |
| `BINGO_TYPE_UICONS_URL` | Optional UICONS type-icon repository; empty uses bundled `templates/bingo/type_icons/`. |
| `BINGO_MASTERFILE_URL` | WatWowMap raw masterfile URL for base stats and featured-attack types. |
| `BINGO_VISION_API_URL` | OpenAI-compatible chat-completions vision endpoint (default `https://api.mistral.ai/v1/chat/completions`). |
| `BINGO_VISION_API_KEY` | Bearer key for vision screenshot analysis (falls back to `MISTRAL_API_KEY`). |
| `BINGO_VISION_MODEL` | Vision model ID (default `mistral-5-0-flash`). |
| `BINGO_WEB_API_PORT` | Localhost HTTP port for the `pogoleiria.pt` Bingo bridge (`0` disables it; production uses `8781` on `127.0.0.1`). |
| `BINGO_WEB_API_SECRET` | Shared bearer token required on all `/bingo/*` bridge endpoints except `/bingo/health`. |
| `BINGO_GUILD_ID` | Discord guild ID served by the HTTP bridge (defaults to the bot's first guild). |

## Scheduler

`cogs/scheduled.py` (`chores` loop) runs `bingo_maintenance` every 6 hours:

1. Refreshes base stats from the masterfile when the local cache is older than 24 hours.
2. Scrapes Pokémon GO news for the next Community Day and announces a new theme with a sample card when the event key changes.
3. Archives and purges player checklists and staff review messages 7 days after an event ends.
