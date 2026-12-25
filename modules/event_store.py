from datetime import datetime


class EventStore:
    def __init__(self, db):
        self.db = db

    async def get_all_event_types(self):
        return await self.db.get_data_from_database(
            "SELECT event_type FROM event GROUP BY event_type"
        )

    async def is_excluded(self, event_type):
        rows = await self.db.get_data_from_database(
            "SELECT type FROM excluded_event_type WHERE type = %s",
            params=(event_type,),
        )
        return len(rows) > 0

    async def add_excluded(self, event_type):
        await self.db.execute_query_to_database(
            "INSERT INTO excluded_event_type (type) VALUES (%s)",
            params=(event_type,),
        )

    async def _forget_ended(self, event_type=None):
        """Mark the excluded events that already ended as told. Without this,
        an included type posts each event that ended while it was excluded.
        Runs before the type leaves the list, so no tick can see them first."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await self.db.execute_query_to_database(
            "UPDATE event JOIN excluded_event_type ON type = event_type "
            "SET notification_end_date = %s "
            "WHERE end <= %s AND notification_end_date IS NULL "
            "AND (%s IS NULL OR type = %s)",
            params=(now, now, event_type, event_type),
        )

    async def remove_excluded(self, event_type):
        await self._forget_ended(event_type)
        return await self.db.execute_query_to_database(
            "DELETE FROM excluded_event_type WHERE type = %s",
            params=(event_type,),
        )

    async def clear_excluded(self):
        count_rows = await self.db.get_data_from_database(
            "SELECT COUNT(*) as count FROM excluded_event_type"
        )
        count = count_rows[0]["count"] if count_rows else 0
        await self._forget_ended()
        await self.db.execute_query_to_database("DELETE FROM excluded_event_type")
        return count
