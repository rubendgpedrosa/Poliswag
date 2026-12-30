import json
import re
import time
from datetime import datetime, timedelta

from modules.http_client import fetch_data
from modules.locale_pt import MONTH_NAMES, PT_MONTHS_SHORT
from modules.utility import FailureStreak, describe_error

# LeekDuck's scraped source rarely changes within a 15-minute window; hitting
# it every minute is wasted load on both our DB and their CDN.
FETCH_EVENTS_INTERVAL_SECONDS = 900
# After a failed fetch: wait this long, and report an outage as an error only
# when it outlives this many attempts (most are one timeout or DNS miss).
FETCH_EVENTS_RETRY_SECONDS = 300
FETCH_EVENTS_ERROR_AFTER = 3
# Ended events older than this are deleted. Nothing reads past events beyond
# the end-of-event notice, and ScrapedDuck stops listing an event long before
# this, so a pruned one is never re-inserted and announced again.
EVENT_RETENTION_DAYS = 90


class EventManager:
    def __init__(self, poliswag):
        self.poliswag = poliswag
        self.events = None
        self._last_events_fetch = 0.0
        self._retry_events_at = 0.0
        self._fetch_failures = FailureStreak(FETCH_EVENTS_ERROR_AFTER)
        self.event_colors = {
            "community-day": 0xFF9D00,  # Orange
            "spotlight-hour": 0xFFD700,  # Gold
            "raid-day": 0xFF0000,  # Red
            "go-battle": 0x800080,  # Purple
            "research": 0x4169E1,  # Royal Blue
            "season": 0x32CD32,  # Lime Green
            "default": 0x3498DB,  # Blue
        }

    async def fetch_events(self):
        """Refresh the stored calendar from the feed.

        A failure is logged here, not raised: the stored calendar stays in
        use, and the scheduler would log a traceback for it every time.
        """
        now = time.time()
        if now - self._last_events_fetch < FETCH_EVENTS_INTERVAL_SECONDS:
            return
        if now < self._retry_events_at:
            return

        try:
            await self._ingest_events()
        except Exception as e:
            self._retry_events_at = now + FETCH_EVENTS_RETRY_SECONDS
            level = "ERROR" if self._fetch_failures.fail() else "WARNING"
            self.poliswag.utility.log_to_file(
                f"Events fetch failed ({self._fetch_failures.count} in a row), "
                f"keeping the stored calendar: {describe_error(e)}",
                level,
            )
            return

        if self._fetch_failures.count:
            self.poliswag.utility.log_to_file(
                f"Events fetch recovered after {self._fetch_failures.count} failures"
            )
        self._fetch_failures.reset()
        self._last_events_fetch = now

    async def _ingest_events(self):
        # fetch_data says why it failed only through its log function: keep
        # the reason for the one message above.
        causes = []
        response = await fetch_data(
            "events", log_fn=lambda message, level="ERROR": causes.append(message)
        )
        if response is None:
            raise RuntimeError("; ".join(causes) or "No response from the events feed")

        self.events = json.loads(response) if isinstance(response, str) else response
        if await self.process_and_store_events() is False:
            raise RuntimeError("Event ingestion incomplete")
        await self.prune_old_events()

    async def prune_old_events(self):
        await self.poliswag.db.execute_query_to_database(
            "DELETE FROM event WHERE end < NOW() - INTERVAL %s DAY",
            params=(EVENT_RETENTION_DAYS,),
        )

    async def process_and_store_events(self):
        if self.events is None:
            return

        # Validate before any writes or cleanup. An empty/error feed must not
        # erase the calendar; incomplete named placeholders are legitimate.
        if not isinstance(self.events, list) or not self.events:
            raise ValueError("Empty or invalid event feed; retaining stored calendar")
        source_slots = {}
        for event in self.events:
            if not isinstance(event, dict) or not isinstance(event.get("name"), str):
                raise ValueError("Invalid event entry; retaining stored calendar")
            if event.get("eventID"):
                slot = (event["name"], event.get("start"), event.get("end"))
                previous = source_slots.setdefault(event["eventID"], slot)
                if previous != slot:
                    raise ValueError(f"Conflicting feed entries for {event['eventID']}")
            if event.get("start") and event.get("end"):
                start = self.poliswag.utility.format_datetime_string(event["start"])
                end = self.poliswag.utility.format_datetime_string(event["end"])
                if end <= start:
                    raise ValueError(f"Invalid event interval: {event['name']}")
        api_names = {
            event.get("name")
            for event in self.events
            if event.get("name") and "unannounced" not in event.get("name", "").lower()
        }

        complete = True

        for event in self.events:
            try:
                start = event.get("start")
                end = event.get("end")
                name = event.get("name")
                image = event.get("image", "")
                event_type = event.get("eventType", "")
                link = event.get("link", "")

                if not all([start, end, name]) or "unannounced" in name.lower():
                    continue

                start = self.poliswag.utility.format_datetime_string(start)
                end = self.poliswag.utility.format_datetime_string(end)

                # Stable feed identity lets a reschedule move the existing row
                # without losing its delivery markers or inserting a second start.
                if event.get("eventID"):
                    existing = await self.poliswag.db.get_data_from_database(
                        "SELECT name, start, notification_date, notification_end_date FROM event WHERE JSON_UNQUOTE(JSON_EXTRACT(extra_data, '$.eventID')) = %s",
                        params=(event["eventID"],),
                    )
                    if len(existing) > 1:
                        # Old scraper revisions used to accumulate copies under
                        # the same source ID. Upsert the current schedule, carry
                        # delivery markers forward, then remove obsolete keys.
                        query, params = self.build_upsert_query(
                            name, start, end, image, event_type, link, event
                        )
                        starts = [
                            r["notification_date"]
                            for r in existing
                            if r.get("notification_date")
                        ]
                        ends = [
                            r["notification_end_date"]
                            for r in existing
                            if r.get("notification_end_date")
                        ]
                        statements = [
                            (query, params),
                            (
                                "UPDATE event SET notification_date = COALESCE(notification_date, %s), notification_end_date = COALESCE(notification_end_date, %s) WHERE name = %s AND start = %s",
                                (
                                    min(starts) if starts else None,
                                    min(ends) if ends else None,
                                    name,
                                    start,
                                ),
                            ),
                        ]
                        for old in existing:
                            if (old["name"], str(old["start"])) != (name, start):
                                statements.append(
                                    (
                                        "DELETE FROM event WHERE name = %s AND start = %s",
                                        (old["name"], old["start"]),
                                    )
                                )
                        await self.poliswag.db.execute_transaction(statements)
                        continue
                    if len(existing) == 1:
                        await self.poliswag.db.execute_query_to_database(
                            "UPDATE event SET name = %s, start = %s, end = %s WHERE name = %s AND start = %s",
                            params=(
                                name,
                                start,
                                end,
                                existing[0]["name"],
                                existing[0]["start"],
                            ),
                        )

                query, params = self.build_upsert_query(
                    name, start, end, image, event_type, link, event
                )
                await self.poliswag.db.execute_query_to_database(query, params=params)
            except Exception as e:
                complete = False
                self.poliswag.utility.log_to_file(
                    f"Error storing event {event.get('name', 'unknown')}: {str(e)}",
                    "WARNING" if self._fetch_failures.count else "ERROR",
                )

        if not complete:
            return False
        # Cleanup only after successful ingestion, using the exact row key.
        # Stable IDs take precedence over names (recurring names are common).
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        future_db_events = await self.poliswag.db.get_data_from_database(
            "SELECT name, start, extra_data FROM event WHERE start > %s",
            params=(now,),
        )
        api_ids = {e.get("eventID") for e in self.events if e.get("eventID")}
        for row in future_db_events:
            source_id = json.loads(row.get("extra_data") or "{}").get("eventID")
            present = source_id in api_ids if source_id else row["name"] in api_names
            if not present:
                await self.poliswag.db.execute_query_to_database(
                    "DELETE FROM event WHERE name = %s AND start = %s AND start > %s",
                    params=(row["name"], row["start"], now),
                )
        return True

    async def check_current_events_changes(self, at_time=None, dry_run=False):
        if dry_run and at_time is not None:
            return await self._dry_run_changes(at_time)

        current_time = (at_time or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        events = await self.poliswag.db.get_data_from_database(
            """
            SELECT name, start, end, event_type, image, link, extra_data, notification_date, notification_end_date,
                CASE
                    WHEN start <= %s AND end > %s THEN 'active'
                    WHEN start <= %s AND end <= %s THEN 'ended'
                END as event_status
            FROM event
            LEFT OUTER JOIN excluded_event_type ON excluded_event_type.type = event.event_type
            WHERE (
                (start <= %s AND end > %s) OR
                (end <= %s AND notification_end_date IS NULL)
            )
            AND excluded_event_type.type IS NULL
            ORDER BY end ASC
            """,
            params=(
                current_time,
                current_time,
                current_time,
                current_time,
                current_time,
                current_time,
                current_time,
            ),
        )
        if not events:
            return None

        started = []
        ended = []
        for event in events:
            try:
                datetime.strptime(str(event["start"]), "%Y-%m-%d %H:%M:%S")
                datetime.strptime(str(event["end"]), "%Y-%m-%d %H:%M:%S")

                if (
                    event["event_status"] == "active"
                    and event.get("notification_date") is None
                ):
                    started.append(event)
                elif (
                    event["event_status"] == "ended"
                    and event.get("notification_end_date") is None
                ):
                    ended.append(event)
            except Exception as e:
                self.poliswag.utility.log_to_file(
                    f"Error processing event {event.get('name', 'unknown')} during notification check: {str(e)}",
                    "ERROR",
                )

        started, ended = await self._without_twins(started, ended)
        if not started and not ended:
            return None
        return {"started": started, "ended": ended}

    async def _without_twins(self, started, ended):
        """Drop the copies of an event ScrapedDuck lists twice.

        The same event often comes as two rows with different times (the
        local-time listing and the in-game 10:00 one: "Halloween 2026 Part I"
        at 00:00 and at 10:00), which announced it twice, hours apart. Its
        start is announced at the earliest copy and its end at the latest;
        the others are suppressed without being posted. A copy the feed adds
        after one of them was announced is suppressed too.
        """
        names = sorted({e["name"] for e in started + ended})
        if not names:
            return started, ended
        rows = await self.poliswag.db.get_data_from_database(
            "SELECT name, start, end, notification_date, notification_end_date "
            f"FROM event WHERE name IN ({', '.join(['%s'] * len(names))})",
            params=tuple(names),
        )
        return drop_twins(started, ended, rows or [])

    async def _dry_run_changes(self, at_time):
        """Find events that transitioned within the minute starting at at_time.
        Ignores notification state — for debugging via !testevent HH:MM."""
        window_start = at_time.strftime("%Y-%m-%d %H:%M:00")
        window_end = (at_time + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:00")
        started = await self.poliswag.db.get_data_from_database(
            """
            SELECT e.name, e.start, e.end, e.event_type, e.image, e.link, e.extra_data FROM event e
            LEFT JOIN excluded_event_type ext ON ext.type = e.event_type
            WHERE e.start >= %s AND e.start < %s AND ext.type IS NULL
            ORDER BY e.start ASC
            """,
            params=(window_start, window_end),
        )
        ended = await self.poliswag.db.get_data_from_database(
            """
            SELECT e.name, e.start, e.end, e.event_type, e.image, e.link, e.extra_data FROM event e
            LEFT JOIN excluded_event_type ext ON ext.type = e.event_type
            WHERE e.end >= %s AND e.end < %s AND ext.type IS NULL
            ORDER BY e.end ASC
            """,
            params=(window_start, window_end),
        )
        if not started and not ended:
            return None
        return {"started": started, "ended": ended}

    def format_end_time(self, end_time, verb="Termina"):
        now = datetime.now()
        if end_time.date() == now.date():
            return f"{verb} às {end_time.strftime('%H:%M')}"
        return (
            f"{verb} a {end_time.day:02d} {PT_MONTHS_SHORT[end_time.month].lower()} "
            f"às {end_time.strftime('%H:%M')}"
        )

    def build_upsert_query(self, name, start, end, image, event_type, link, event):
        extra = json.dumps(event)
        return (
            """
            INSERT INTO event(name, start, end, image, event_type, link, extra_data, notification_date, notification_end_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, NULL)
            ON DUPLICATE KEY UPDATE
            end = VALUES(end),
            image = %s,
            event_type = %s,
            link = %s,
            extra_data = %s
            """,
            (
                name,
                start,
                end,
                image,
                event_type,
                link,
                extra,
                image,
                event_type,
                link,
                extra,
            ),
        )

    async def mark_event_notified(self, event, event_date, is_end=False):
        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        field_name = "notification_end_date" if is_end else "notification_date"
        date_field = "end" if is_end else "start"

        await self.poliswag.db.execute_query_to_database(
            f"UPDATE event SET {field_name} = %s WHERE name = %s AND {date_field} = %s",
            params=(
                current_time,
                event["name"],
                event_date.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )

    def get_event_type_key(self, event_type):
        event_type = event_type.lower()
        # "raid" first: "raid-day" and "raid-hour" are raids, not the other two.
        if "raid" in event_type:
            return "raid-day"
        elif "community" in event_type or "day" in event_type:
            return "community-day"
        elif "spotlight" in event_type or "hour" in event_type:
            return "spotlight-hour"
        elif "battle" in event_type or "league" in event_type:
            return "go-battle"
        elif "research" in event_type:
            return "research"
        elif "season" in event_type:
            return "season"
        return "default"

    def get_event_emoji(self, event_type):
        event_type = event_type.lower()

        if "community" in event_type:
            return "🌟"
        if "spotlight" in event_type:
            return "🔦"
        if "raid" in event_type:
            return "🛡️"
        # Dynamax, before "battle" catches "max-battles".
        if "max-" in event_type:
            return "🌀"
        if "battle" in event_type:
            return "⚔️"
        if "research" in event_type:
            return "🔍"
        if "season" in event_type:
            return "🍂"
        # One emoji per type, never a random one: the same event used to get
        # 🎯 when it started and 🎡 when it ended.
        return {
            "go-pass": "🎟️",
            "choose-your-path": "🧭",
            "pokemon-go-fest": "🎪",
            "pokemon-go-tour": "🎪",
            "wild-area": "🎪",
            "twitch-drops": "📺",
        }.get(event_type, "📅")

    async def get_weekly_events(self):
        now = datetime.now()
        week_start = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        week_end = week_start + timedelta(days=6, hours=23, minutes=59, seconds=59)
        rows = await self.poliswag.db.get_data_from_database(
            """
            SELECT e.name, MIN(e.start) AS start, MAX(e.end) AS end, e.image, e.event_type, e.link
            FROM event e
            LEFT JOIN excluded_event_type ext ON ext.type = e.event_type
            WHERE e.end > %s AND e.start <= %s
            AND ext.type IS NULL
            AND e.name NOT LIKE '[Promo Code]%%'
            GROUP BY e.name, e.image, e.event_type, e.link
            ORDER BY MIN(e.start) ASC
            """,
            params=(
                now.strftime("%Y-%m-%d %H:%M:%S"),
                week_end.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )

        def is_generic_name(name):
            return any(word in MONTH_NAMES for word in name.lower().split())

        # Deduplicate by exact name first
        by_name = {}
        for row in rows:
            if row["name"] not in by_name:
                by_name[row["name"]] = row

        # Then per (start, end, event_type): a generic name ("October ...")
        # gives way to the specific ones. Specific names all stay: the 5-star,
        # Mega and Shadow rotations normally change together.
        by_slot = {}
        for row in by_name.values():
            slot_key = (str(row["start"]), str(row["end"]), row["event_type"])
            by_slot.setdefault(slot_key, []).append(row)

        events = []
        for slot in by_slot.values():
            specific = [row for row in slot if not is_generic_name(row["name"])]
            events.extend(specific or slot[:1])
        return events

    def get_event_link(self, event):
        if event.get("link") and "leekduck.com" in event.get("link"):
            return event.get("link")

        event_name = event.get("name", "").strip()
        if not event_name:
            return None

        url_name = re.sub(r"[^\w\s-]", "", event_name.lower())
        url_name = re.sub(r"[\s-]+", "-", url_name)

        event_type_path = "events"
        event_type = event.get("event_type", "").lower()

        if "community" in event_type and "day" in event_type:
            event_type_path = "community-day"
        elif "spotlight" in event_type:
            event_type_path = "spotlight-hour"
        elif "raid" in event_type or "battle" in event_type:
            event_type_path = "raid-day"
        elif "research" in event_type:
            event_type_path = "research"
        elif "season" in event_type:
            event_type_path = "season"

        return f"https://www.leekduck.com/{event_type_path}/{url_name}"


def drop_twins(started, ended, rows):
    """`started` and `ended` without the copies of a same-named event whose
    time overlaps theirs: a start only from the earliest copy, an end only
    from the latest, and one per name in a batch; none at all once an
    overlapping copy was announced. `rows` are every stored event with those
    names. Times compare as "YYYY-MM-DD HH:MM:SS" text."""
    spans, announced = {}, {"notification_date": set(), "notification_end_date": set()}
    for row in rows:
        span = (str(row["start"]), str(row["end"]))
        spans.setdefault(row["name"], []).append(span)
        for marker, marked in announced.items():
            if row.get(marker):
                marked.add((row["name"], span))

    def twins(event):
        me = (str(event["start"]), str(event["end"]))
        return me, [
            t
            for t in spans.get(event["name"], [])
            if t != me and t[0] < me[1] and me[0] < t[1]
        ]

    def keep(events, is_first, marker):
        kept, seen = [], set()
        for event in events:
            me, others = twins(event)
            if event["name"] in seen or not is_first(me, others):
                continue
            if any((event["name"], t) in announced[marker] for t in others):
                continue
            seen.add(event["name"])
            kept.append(event)
        return kept

    def earliest(me, others):
        return not any(t < me for t in others)

    def latest(me, others):
        return not any((t[1], t[0]) > (me[1], me[0]) for t in others)

    return (
        keep(started, earliest, "notification_date"),
        keep(ended, latest, "notification_end_date"),
    )
