-- Migration 050
-- The bot keeps its state in the single row of `poliswag` and only ever
-- UPDATEs it. A database built from the migrations had no row, so no watermark
-- was ever saved. Inserts only into an empty table.
INSERT INTO poliswag (scanned)
SELECT 0 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM poliswag);
