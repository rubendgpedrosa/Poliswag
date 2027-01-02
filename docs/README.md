# Poliswag documentation

Map of everything under `docs/`. Start with [`context.md`](context.md) — the orientation you read every session. This file is where to find the rest; open a topic only when the task touches it.

Repo-level: [`../README.md`](../README.md) (setup, `make` targets, commands, project layout).

## Core

| File | Read when |
|---|---|
| [`context.md`](context.md) | every session — what it is, stack, entry point, module/cog map, databases, conventions |

## Context topics (`docs/context/`)

| File | Read when |
|---|---|
| [`modules.md`](context/modules.md) | a module's behaviour, limits or rationale |
| [`cogs.md`](context/cogs.md) | a command's syntax, auth or behaviour |
| [`config.md`](context/config.md) | endpoints, env vars, dev vs prod |
| [`conventions.md`](context/conventions.md) | permissions/`!help`, state, migrations, scheduler, copy |
| [`database.md`](context/database.md) | table columns, or reading scanner/Dragonite/Poracle tables |
| [`quests.md`](context/quests.md) | quest commands, the `quests.json` export contract, quest maps |
| [`trades.md`](context/trades.md) | `!pokedex` codes, the digest, trade DMs/announcer, shared trade tables |
| [`hundo-alerts.md`](context/hundo-alerts.md) | the 100IV DMs, their Poracle rules/template, or the site's switch |
| [`bingo.md`](context/bingo.md) | Community Day Bingo cards, scraping, Mistral vision verification and standings |
| [`events.md`](context/events.md) | event ingestion, Lisbon-time storage, CONVIVIO delivery/acks, repair tool, tests |
| [`event-panel.md`](context/event-panel.md) | `!eventpanel`, the Eventos role button, its @everyone behaviour |
| [`new-forts.md`](context/new-forts.md) | the message about new Pokéstops and Gyms, its moderator question, `state/new-forts.json` |
| [`raid-board.md`](context/raid-board.md) | the raid board, the groups and their threads, the answer to "onde andam?" |
| [`moderation.md`](context/moderation.md) | the `ignorar-este-canal` trap: ban/purge/unban, invite DM |
| [`host-ops.md`](context/host-ops.md) | the host watchdog restarting Poliswag, `scripts/dm_owner.py`, backup-failure DMs |
| [`scanner-updates.md`](context/scanner-updates.md) | host-side scanner update staging and session-protected recovery |
| [`shiny-access-requests.md`](context/shiny-access-requests.md) | shiny-map access request embeds and moderator decisions |
| [`shiny-event-digests.md`](context/shiny-event-digests.md) | opt-in event shiny summaries (`!shiny eventos`), delivery and cooldown persistence |
| [`shundo-mentions.md`](context/shundo-mentions.md) | per-player Shundo channel mentions and Poracle templates |
| [`spawn-history.md`](context/spawn-history.md) | raw spawn retention, unfiltered leaderboards, JSON export and coverage gaps |
| [`agents.md`](context/agents.md) | owner Hermes chat, explicit Claude/Codex jobs, host executor, review worktrees — read owner-protocol vs public-safeguards section only as needed |
| [`background-predictions.md`](context/background-predictions.md) | bot model/rules (rendering in PoGoLeiria `background-predictions.md`; shared Poracle template contract here) |
| [`alert-noise-cleanup.md`](context/alert-noise-cleanup.md) | dated 2026-10-15 run record (not policy; do not extend — archive future runs) |
| [`pokedex-validation-alerts.md`](context/pokedex-validation-alerts.md) | Pokédex validation owner alerts |
| [`adb-server.md`](context/adb-server.md) | the shared ADB server |

- [Curated costume catalogue](context/costume-catalogue.md) — real identities, provenance, preserved selections and coordinated manual release.
