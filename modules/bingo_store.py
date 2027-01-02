"""MariaDB persistence for Community Day Bingo via Poliswag's shared DB handle."""

from __future__ import annotations

import datetime as dt
import json

from modules.bingo_judge import VERIFIED, rank_placements
from modules.bingo_models import Placement, Theme


def _loads(raw: str | None, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _parse_int_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def _dump_int_list(ids: list[int]) -> str:
    return ",".join(str(x) for x in sorted(set(ids)))


class BingoStore:
    """Async DB repository backed by `poliswag.db` (tables from migration 051)."""

    def __init__(self, db) -> None:
        self.db = db

    # ---- global scraped theme ----

    async def get_scraped_theme(self) -> Theme | None:
        rows = await self.db.get_data_from_database(
            "SELECT scraped_theme_json FROM bingo_state WHERE id = 1"
        )
        if not rows or not rows[0].get("scraped_theme_json"):
            return None
        raw = _loads(rows[0]["scraped_theme_json"], None)
        return Theme.from_dict(raw) if isinstance(raw, dict) else None

    async def set_scraped_theme(
        self, theme: Theme, *, announced_key: str | None = None
    ) -> None:
        payload = json.dumps(theme.to_dict(), ensure_ascii=False)
        if announced_key is not None:
            await self.db.execute_query_to_database(
                "INSERT INTO bingo_state (id, scraped_theme_json, last_announced_key) "
                "VALUES (1, %s, %s) "
                "ON DUPLICATE KEY UPDATE scraped_theme_json = VALUES(scraped_theme_json), "
                "last_announced_key = VALUES(last_announced_key)",
                params=(payload, announced_key),
            )
        else:
            await self.db.execute_query_to_database(
                "INSERT INTO bingo_state (id, scraped_theme_json) VALUES (1, %s) "
                "ON DUPLICATE KEY UPDATE scraped_theme_json = VALUES(scraped_theme_json)",
                params=(payload,),
            )

    async def get_last_announced_key(self) -> str | None:
        rows = await self.db.get_data_from_database(
            "SELECT last_announced_key FROM bingo_state WHERE id = 1"
        )
        if not rows:
            return None
        return rows[0].get("last_announced_key") or None

    async def set_last_announced_key(self, event_key: str) -> None:
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_state (id, last_announced_key) VALUES (1, %s) "
            "ON DUPLICATE KEY UPDATE last_announced_key = VALUES(last_announced_key)",
            params=(event_key,),
        )

    # ---- per-guild config & staff ----

    async def _get_config_row(self, guild_id: int) -> dict:
        rows = await self.db.get_data_from_database(
            "SELECT uicons_url, type_uicons_url, manual_theme_json, "
            "staff_role_ids, staff_user_ids FROM bingo_config WHERE guild_id = %s",
            params=(guild_id,),
        )
        return rows[0] if rows else {}

    async def get_manual_theme(self, guild_id: int) -> Theme | None:
        row = await self._get_config_row(guild_id)
        raw = _loads(row.get("manual_theme_json"), None)
        return Theme.from_dict(raw) if isinstance(raw, dict) else None

    async def set_manual_theme(self, guild_id: int, theme: Theme | None) -> None:
        payload = json.dumps(theme.to_dict(), ensure_ascii=False) if theme else None
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_config (guild_id, manual_theme_json) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE manual_theme_json = VALUES(manual_theme_json)",
            params=(guild_id, payload),
        )

    async def get_uicons_url(self, guild_id: int) -> str | None:
        row = await self._get_config_row(guild_id)
        return row.get("uicons_url") or None

    async def set_uicons_url(self, guild_id: int, url: str) -> None:
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_config (guild_id, uicons_url) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE uicons_url = VALUES(uicons_url)",
            params=(guild_id, url),
        )

    async def get_type_uicons_url(self, guild_id: int) -> str | None:
        row = await self._get_config_row(guild_id)
        val = row.get("type_uicons_url")
        return val if val else None

    async def set_type_uicons_url(self, guild_id: int, url: str) -> None:
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_config (guild_id, type_uicons_url) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE type_uicons_url = VALUES(type_uicons_url)",
            params=(guild_id, url or None),
        )

    async def get_staff(self, guild_id: int) -> tuple[list[int], list[int]]:
        row = await self._get_config_row(guild_id)
        return (
            _parse_int_list(row.get("staff_role_ids")),
            _parse_int_list(row.get("staff_user_ids")),
        )

    async def set_staff(
        self, guild_id: int, role_ids: list[int], user_ids: list[int]
    ) -> None:
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_config (guild_id, staff_role_ids, staff_user_ids) "
            "VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE staff_role_ids = VALUES(staff_role_ids), "
            "staff_user_ids = VALUES(staff_user_ids)",
            params=(guild_id, _dump_int_list(role_ids), _dump_int_list(user_ids)),
        )

    # ---- player entries & checklists ----

    async def get_entry(
        self, guild_id: int, event_key: str, user_id: int
    ) -> dict | None:
        rows = await self.db.get_data_from_database(
            "SELECT reroll_count, joined_at, complete_at_ms, squares_json, meta_json "
            "FROM bingo_entry WHERE guild_id = %s AND event_key = %s AND user_id = %s",
            params=(guild_id, event_key, user_id),
        )
        if not rows:
            return None
        row = rows[0]
        raw_sq = _loads(row.get("squares_json"), {})
        squares = (
            {int(k): v for k, v in raw_sq.items()} if isinstance(raw_sq, dict) else {}
        )
        return {
            "reroll_count": int(row.get("reroll_count") or 0),
            "joined_at": row.get("joined_at"),
            "complete_at_ms": (
                int(row["complete_at_ms"])
                if row.get("complete_at_ms") is not None
                else None
            ),
            "squares": squares,
            "meta": _loads(row.get("meta_json"), {}),
        }

    async def join_entry(
        self, guild_id: int, event_key: str, user_id: int, meta: dict
    ) -> bool:
        existing = await self.get_entry(guild_id, event_key, user_id)
        if existing is not None:
            return False
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await self.db.execute_query_to_database(
            "INSERT IGNORE INTO bingo_entry "
            "(guild_id, event_key, user_id, reroll_count, joined_at, squares_json, meta_json) "
            "VALUES (%s, %s, %s, 0, %s, %s, %s)",
            params=(
                guild_id,
                event_key,
                user_id,
                now,
                "{}",
                json.dumps(meta, ensure_ascii=False),
            ),
        )
        return True

    async def increment_reroll(
        self, guild_id: int, event_key: str, user_id: int
    ) -> int:
        await self.db.execute_query_to_database(
            "UPDATE bingo_entry SET reroll_count = reroll_count + 1, "
            "squares_json = '{}', complete_at_ms = NULL "
            "WHERE guild_id = %s AND event_key = %s AND user_id = %s",
            params=(guild_id, event_key, user_id),
        )
        entry = await self.get_entry(guild_id, event_key, user_id)
        return entry["reroll_count"] if entry else 0

    async def save_squares(
        self,
        guild_id: int,
        event_key: str,
        user_id: int,
        squares: dict[int, dict],
        *,
        complete_at_ms: int | None | object = ...,
    ) -> None:
        payload = json.dumps(
            {str(k): v for k, v in squares.items()}, ensure_ascii=False
        )
        if complete_at_ms is ...:
            await self.db.execute_query_to_database(
                "UPDATE bingo_entry SET squares_json = %s "
                "WHERE guild_id = %s AND event_key = %s AND user_id = %s",
                params=(payload, guild_id, event_key, user_id),
            )
        else:
            await self.db.execute_query_to_database(
                "UPDATE bingo_entry SET squares_json = %s, complete_at_ms = %s "
                "WHERE guild_id = %s AND event_key = %s AND user_id = %s",
                params=(payload, complete_at_ms, guild_id, event_key, user_id),
            )

    async def finish_if_done(
        self, guild_id: int, event_key: str, user_id: int, total: int
    ) -> int | None:
        entry = await self.get_entry(guild_id, event_key, user_id)
        if entry is None:
            return None
        done = [sq for sq in entry["squares"].values() if sq.get("status") == VERIFIED]
        if len(done) < total:
            return None
        at = max(
            int(sq.get("evidence_at") or sq.get("submitted_at") or 0) for sq in done
        )
        await self.save_squares(
            guild_id, event_key, user_id, entry["squares"], complete_at_ms=at
        )
        return at

    async def list_event_entries(self, guild_id: int, event_key: str) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT user_id, complete_at_ms, meta_json "
            "FROM bingo_entry WHERE guild_id = %s AND event_key = %s",
            params=(guild_id, event_key),
        )
        return [
            {
                "user_id": int(r["user_id"]),
                "complete_at_ms": (
                    int(r["complete_at_ms"])
                    if r.get("complete_at_ms") is not None
                    else None
                ),
                "meta": _loads(r.get("meta_json"), {}),
            }
            for r in rows
        ]

    async def list_event_leaderboard(self, guild_id: int, event_key: str) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT user_id, joined_at, complete_at_ms, squares_json "
            "FROM bingo_entry WHERE guild_id = %s AND event_key = %s",
            params=(guild_id, event_key),
        )
        out = []
        for r in rows:
            raw_sq = _loads(r.get("squares_json"), {})
            squares = {int(k): v for k, v in raw_sq.items()}
            out.append(
                {
                    "user_id": int(r["user_id"]),
                    "joined_at": r.get("joined_at"),
                    "complete_at_ms": (
                        int(r["complete_at_ms"])
                        if r.get("complete_at_ms") is not None
                        else None
                    ),
                    "squares": squares,
                }
            )
        return out

    async def rankings(self, guild_id: int, event_key: str) -> list[Placement]:
        entries = await self.list_event_entries(guild_id, event_key)
        times = {
            e["user_id"]: e["complete_at_ms"]
            for e in entries
            if e["complete_at_ms"] is not None
        }
        return rank_placements(times)

    async def active_event_guilds(self, event_key: str) -> list[int]:
        rows = await self.db.get_data_from_database(
            "SELECT DISTINCT guild_id FROM bingo_entry WHERE event_key = %s",
            params=(event_key,),
        )
        return [int(r["guild_id"]) for r in rows]

    # ---- reviews ----

    async def create_review(
        self,
        review_id: str,
        guild_id: int,
        event_key: str,
        user_id: int,
        stage: str,
        square_idx: int,
        reason: str,
        submitted_at_ms: int,
    ) -> None:
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_review "
            "(review_id, guild_id, event_key, user_id, stage, square_idx, reason, status, submitted_at_ms) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 'open', %s)",
            params=(
                review_id,
                guild_id,
                event_key,
                user_id,
                stage,
                square_idx,
                reason,
                submitted_at_ms,
            ),
        )

    async def attach_review_message(
        self, review_id: str, channel_id: int, message_id: int
    ) -> None:
        await self.db.execute_query_to_database(
            "UPDATE bingo_review SET channel_id = %s, message_id = %s WHERE review_id = %s",
            params=(channel_id, message_id, review_id),
        )

    async def find_open_review_by_message(
        self, guild_id: int, message_id: int
    ) -> dict | None:
        rows = await self.db.get_data_from_database(
            "SELECT review_id, guild_id, event_key, user_id, stage, square_idx, "
            "reason, status, submitted_at_ms FROM bingo_review "
            "WHERE guild_id = %s AND message_id = %s AND status = 'open' LIMIT 1",
            params=(guild_id, message_id),
        )
        return rows[0] if rows else None

    async def get_review(self, review_id: str) -> dict | None:
        rows = await self.db.get_data_from_database(
            "SELECT review_id, guild_id, event_key, user_id, stage, square_idx, "
            "reason, status, submitted_at_ms FROM bingo_review WHERE review_id = %s",
            params=(review_id,),
        )
        return rows[0] if rows else None

    async def close_review(self, review_id: str, status: str, decided_by: int) -> None:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await self.db.execute_query_to_database(
            "UPDATE bingo_review SET status = %s, decided_by = %s, decided_at = %s "
            "WHERE review_id = %s",
            params=(status, decided_by, now, review_id),
        )

    # ---- tracked messages & retention ----

    async def track_message(
        self,
        guild_id: int,
        event_key: str,
        channel_id: int,
        message_id: int,
        purge_after: dt.date,
    ) -> None:
        await self.db.execute_query_to_database(
            "INSERT INTO bingo_tracked_message "
            "(guild_id, event_key, channel_id, message_id, purge_after) "
            "VALUES (%s, %s, %s, %s, %s)",
            params=(
                guild_id,
                event_key,
                channel_id,
                message_id,
                purge_after.isoformat(),
            ),
        )

    async def expired_messages(self, today: dt.date) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT id, guild_id, channel_id, message_id FROM bingo_tracked_message "
            "WHERE purge_after <= %s",
            params=(today.isoformat(),),
        )
        return [
            {
                "id": int(r["id"]),
                "guild_id": int(r["guild_id"]),
                "channel_id": int(r["channel_id"]),
                "message_id": int(r["message_id"]),
            }
            for r in rows
        ]

    async def delete_tracked_message_row(self, row_id: int) -> None:
        await self.db.execute_query_to_database(
            "DELETE FROM bingo_tracked_message WHERE id = %s", params=(row_id,)
        )

    async def purge_expired_entries(self, today: dt.date) -> int:
        rows = await self.db.get_data_from_database(
            "SELECT DISTINCT guild_id, event_key, meta_json FROM bingo_entry"
        )
        removed = 0
        for row in rows:
            meta = _loads(row.get("meta_json"), {})
            purge_str = meta.get("purge_after")
            if not purge_str:
                continue
            try:
                purge_dt = dt.date.fromisoformat(purge_str)
            except ValueError:
                continue
            if purge_dt <= today:
                gid = int(row["guild_id"])
                ekey = row["event_key"]
                await self.archive_event(
                    gid,
                    ekey,
                    meta.get("title") or ekey,
                    meta.get("month") or today.strftime("%Y-%m"),
                )
                await self.db.execute_query_to_database(
                    "DELETE FROM bingo_entry WHERE guild_id = %s AND event_key = %s",
                    params=(gid, ekey),
                )
                await self.db.execute_query_to_database(
                    "DELETE FROM bingo_review WHERE guild_id = %s AND event_key = %s",
                    params=(gid, ekey),
                )
                removed += 1
        return removed

    # ---- winner archives ----

    async def archive_event(
        self, guild_id: int, event_key: str, title: str, month_key: str
    ) -> bool:
        entries = await self.list_event_entries(guild_id, event_key)
        if not entries:
            return False
        placements = await self.rankings(guild_id, event_key)
        payload = json.dumps(
            [
                {
                    "user_id": p.user_id,
                    "rank": p.rank,
                    "complete_at": p.complete_at,
                }
                for p in placements
            ]
        )
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await self.db.execute_query_to_database(
            "INSERT IGNORE INTO bingo_winner_archive "
            "(guild_id, event_key, title, month_key, entrants, placements_json, archived_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            params=(guild_id, event_key, title, month_key, len(entries), payload, now),
        )
        return True

    async def get_archived_winners(
        self, guild_id: int, month_key: str | None = None
    ) -> list[dict]:
        if month_key:
            rows = await self.db.get_data_from_database(
                "SELECT event_key, title, month_key, entrants, placements_json, archived_at "
                "FROM bingo_winner_archive WHERE guild_id = %s AND month_key = %s "
                "ORDER BY archived_at ASC",
                params=(guild_id, month_key),
            )
        else:
            rows = await self.db.get_data_from_database(
                "SELECT event_key, title, month_key, entrants, placements_json, archived_at "
                "FROM bingo_winner_archive WHERE guild_id = %s "
                "ORDER BY month_key DESC, archived_at DESC LIMIT 1",
                params=(guild_id,),
            )
        out = []
        for row in rows:
            raw_p = _loads(row.get("placements_json"), [])
            placements = [
                Placement(int(p["user_id"]), int(p["complete_at"]), int(p["rank"]))
                for p in raw_p
            ]
            out.append(
                {
                    "event_key": row["event_key"],
                    "title": row["title"],
                    "month": row["month_key"],
                    "entrants": int(row["entrants"]),
                    "placements": placements,
                }
            )
        return out

    async def list_archive_months(self, guild_id: int) -> list[str]:
        rows = await self.db.get_data_from_database(
            "SELECT DISTINCT month_key FROM bingo_winner_archive "
            "WHERE guild_id = %s ORDER BY month_key DESC",
            params=(guild_id,),
        )
        return [str(r["month_key"]) for r in rows if r.get("month_key")]

    async def list_recent_archives(self, guild_id: int, limit: int = 6) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT event_key, title, month_key, entrants, placements_json, archived_at "
            "FROM bingo_winner_archive WHERE guild_id = %s "
            "ORDER BY month_key DESC, archived_at DESC LIMIT %s",
            params=(guild_id, int(limit)),
        )
        out = []
        for row in rows:
            raw_p = _loads(row.get("placements_json"), [])
            placements = [
                Placement(int(p["user_id"]), int(p["complete_at"]), int(p["rank"]))
                for p in raw_p
            ]
            out.append(
                {
                    "event_key": row["event_key"],
                    "title": row["title"],
                    "month": row["month_key"],
                    "entrants": int(row["entrants"]),
                    "placements": placements,
                }
            )
        return out

    # ---- persistent badges, check-ins & web mod queue ----

    async def upsert_badge(
        self,
        guild_id: int,
        event_key: str,
        user_id: int,
        *,
        title: str,
        month_key: str,
        featured_dex: int | None = None,
        featured_form: int = 0,
        tier: str = "participant",
        rank_pos: int | None = None,
        verified_squares: int = 0,
        attended_meetup: bool = False,
        first_verified_at_ms: int | None = None,
        completed_at_ms: int | None = None,
    ) -> None:
        rank_order = {"participant": 1, "meetup": 2, "finisher": 3, "podium": 4}
        existing_rows = await self.db.get_data_from_database(
            "SELECT tier, rank_pos, verified_squares, attended_meetup, "
            "first_verified_at_ms, completed_at_ms "
            "FROM bingo_badge WHERE guild_id = %s AND event_key = %s AND user_id = %s",
            params=(guild_id, event_key, user_id),
        )
        if existing_rows:
            ex = existing_rows[0]
            old_tier = str(ex.get("tier") or "participant")
            if rank_order.get(old_tier, 0) > rank_order.get(tier, 0):
                tier = old_tier
            verified_squares = max(
                int(ex.get("verified_squares") or 0), int(verified_squares)
            )
            attended_meetup = bool(ex.get("attended_meetup")) or bool(attended_meetup)
            if ex.get("first_verified_at_ms") is not None:
                old_first = int(ex["first_verified_at_ms"])
                first_verified_at_ms = (
                    min(old_first, first_verified_at_ms)
                    if first_verified_at_ms is not None
                    else old_first
                )
            if ex.get("completed_at_ms") is not None and completed_at_ms is None:
                completed_at_ms = int(ex["completed_at_ms"])
            if ex.get("rank_pos") is not None and rank_pos is None:
                rank_pos = int(ex["rank_pos"])
        await self.db.execute_query(
            "INSERT INTO bingo_badge "
            "(guild_id, event_key, user_id, title, month_key, featured_dex, featured_form, "
            "tier, rank_pos, verified_squares, attended_meetup, first_verified_at_ms, completed_at_ms) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "title = VALUES(title), month_key = VALUES(month_key), "
            "featured_dex = COALESCE(VALUES(featured_dex), featured_dex), "
            "featured_form = VALUES(featured_form), tier = VALUES(tier), "
            "rank_pos = VALUES(rank_pos), verified_squares = VALUES(verified_squares), "
            "attended_meetup = VALUES(attended_meetup), "
            "first_verified_at_ms = VALUES(first_verified_at_ms), "
            "completed_at_ms = VALUES(completed_at_ms)",
            params=(
                guild_id,
                event_key,
                user_id,
                title[:255],
                month_key[:7],
                featured_dex,
                int(featured_form or 0),
                tier,
                rank_pos,
                int(verified_squares),
                1 if attended_meetup else 0,
                first_verified_at_ms,
                completed_at_ms,
            ),
        )

    async def all_time_leaderboard(self, guild_id: int) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT user_id, event_key, month_key, tier, rank_pos, "
            "verified_squares, attended_meetup, completed_at_ms "
            "FROM bingo_badge WHERE guild_id = %s ORDER BY month_key DESC",
            params=(guild_id,),
        )
        by_user: dict[int, dict] = {}
        for row in rows:
            uid = int(row["user_id"])
            bucket = by_user.setdefault(
                uid,
                {
                    "user_id": uid,
                    "events_attended": 0,
                    "bingos_completed": 0,
                    "meetups_attended": 0,
                    "podiums": 0,
                    "best_rank": None,
                    "total_verified": 0,
                    "months": set(),
                },
            )
            bucket["events_attended"] += 1
            if row.get("completed_at_ms") is not None:
                bucket["bingos_completed"] += 1
            if row.get("attended_meetup"):
                bucket["meetups_attended"] += 1
            rpos = int(row["rank_pos"]) if row.get("rank_pos") is not None else None
            if rpos is not None:
                if rpos <= 3:
                    bucket["podiums"] += 1
                if bucket["best_rank"] is None or rpos < bucket["best_rank"]:
                    bucket["best_rank"] = rpos
            bucket["total_verified"] += int(row.get("verified_squares") or 0)
            if row.get("month_key"):
                bucket["months"].add(str(row["month_key"]))

        def _streak(months: set[str]) -> int:
            if not months:
                return 0
            ordered = sorted(months, reverse=True)
            streak = 1
            for idx in range(len(ordered) - 1):
                try:
                    y1, m1 = map(int, ordered[idx].split("-"))
                    y2, m2 = map(int, ordered[idx + 1].split("-"))
                except ValueError:
                    break
                if (y1 * 12 + m1) - (y2 * 12 + m2) == 1:
                    streak += 1
                else:
                    break
            return streak

        out = []
        for item in by_user.values():
            months = item.pop("months")
            item["streak"] = _streak(months)
            out.append(item)
        out.sort(
            key=lambda x: (
                -x["bingos_completed"],
                -x["events_attended"],
                x["best_rank"] if x["best_rank"] is not None else 9999,
                -x["total_verified"],
                x["user_id"],
            )
        )
        return out

    async def list_open_reviews(self, guild_id: int) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT review_id, guild_id, event_key, user_id, stage, square_idx, "
            "reason, status, submitted_at_ms, channel_id, message_id "
            "FROM bingo_review WHERE guild_id = %s AND status = 'open' "
            "ORDER BY submitted_at_ms ASC",
            params=(guild_id,),
        )
        return [
            {
                "review_id": str(r["review_id"]),
                "guild_id": int(r["guild_id"]),
                "event_key": str(r["event_key"]),
                "user_id": int(r["user_id"]),
                "stage": str(r["stage"]),
                "square_idx": int(r["square_idx"]),
                "reason": str(r.get("reason") or ""),
                "status": str(r["status"]),
                "submitted_at_ms": int(r["submitted_at_ms"]),
                "channel_id": int(r["channel_id"]) if r.get("channel_id") else None,
                "message_id": int(r["message_id"]) if r.get("message_id") else None,
            }
            for r in rows
        ]

    async def create_checkin_code(
        self,
        *,
        code: str,
        guild_id: int,
        event_key: str,
        title: str,
        month_key: str,
        featured_dex: int | None,
        featured_form: int,
        created_by: int,
        expires_at: dt.datetime,
    ) -> dict:
        await self.db.execute_query(
            "INSERT INTO bingo_checkin_code "
            "(code, guild_id, event_key, title, month_key, featured_dex, featured_form, "
            "created_by, expires_at, active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1)",
            params=(
                code,
                guild_id,
                event_key,
                title[:255],
                month_key[:7],
                featured_dex,
                int(featured_form or 0),
                created_by,
                expires_at.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        return {
            "code": code,
            "event_key": event_key,
            "title": title,
            "month_key": month_key,
            "featured_dex": featured_dex,
            "featured_form": featured_form,
            "expires_at": expires_at.replace(tzinfo=dt.timezone.utc).isoformat(),
        }

    async def get_checkin_code(self, guild_id: int, code: str) -> dict | None:
        rows = await self.db.get_data_from_database(
            "SELECT code, guild_id, event_key, title, month_key, featured_dex, "
            "featured_form, expires_at, active "
            "FROM bingo_checkin_code WHERE guild_id = %s AND code = %s",
            params=(guild_id, code.strip().upper()),
        )
        if not rows:
            return None
        r = rows[0]
        return {
            "code": str(r["code"]),
            "guild_id": int(r["guild_id"]),
            "event_key": str(r["event_key"]),
            "title": str(r["title"]),
            "month_key": str(r["month_key"]),
            "featured_dex": (
                int(r["featured_dex"]) if r.get("featured_dex") is not None else None
            ),
            "featured_form": int(r.get("featured_form") or 0),
            "expires_at": r.get("expires_at"),
            "active": bool(r.get("active")),
        }

    async def list_active_checkins(self, guild_id: int) -> list[dict]:
        rows = await self.db.get_data_from_database(
            "SELECT code, event_key, title, month_key, featured_dex, featured_form, expires_at "
            "FROM bingo_checkin_code "
            "WHERE guild_id = %s AND active = 1 AND expires_at > UTC_TIMESTAMP() "
            "ORDER BY created_at DESC LIMIT 5",
            params=(guild_id,),
        )
        out = []
        for r in rows:
            exp = r.get("expires_at")
            exp_iso = (
                exp.replace(tzinfo=dt.timezone.utc).isoformat()
                if isinstance(exp, dt.datetime)
                else str(exp)
            )
            out.append(
                {
                    "code": str(r["code"]),
                    "event_key": str(r["event_key"]),
                    "title": str(r["title"]),
                    "month_key": str(r["month_key"]),
                    "featured_dex": (
                        int(r["featured_dex"])
                        if r.get("featured_dex") is not None
                        else None
                    ),
                    "featured_form": int(r.get("featured_form") or 0),
                    "expires_at": exp_iso,
                }
            )
        return out
