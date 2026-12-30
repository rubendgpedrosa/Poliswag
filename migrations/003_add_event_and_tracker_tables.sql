-- Migration 003
-- The event calendar and the quest tracker tables, which were created by hand
-- in production. Numbered before 048, which alters tracked_quest_reward. On a
-- database that already has them every statement here changes nothing.
CREATE TABLE IF NOT EXISTS event (
  name                  VARCHAR(255) NOT NULL,
  start                 DATETIME     NOT NULL,
  end                   DATETIME     NULL,
  notification_date     DATETIME     NULL,
  image                 VARCHAR(255) NULL,
  event_type            VARCHAR(50)  NULL,
  link                  VARCHAR(255) NULL,
  extra_data            LONGTEXT     NULL,
  notification_end_date DATETIME     NULL,
  PRIMARY KEY (name, start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- For an event table older than these columns (mock_database, old backups).
ALTER TABLE event
  ADD COLUMN IF NOT EXISTS image                 VARCHAR(255) NULL,
  ADD COLUMN IF NOT EXISTS event_type            VARCHAR(50)  NULL,
  ADD COLUMN IF NOT EXISTS link                  VARCHAR(255) NULL,
  ADD COLUMN IF NOT EXISTS extra_data            LONGTEXT     NULL,
  ADD COLUMN IF NOT EXISTS notification_end_date DATETIME     NULL;

CREATE TABLE IF NOT EXISTS tracked_quest_reward (
  target      VARCHAR(255) DEFAULT NULL,
  creator     VARCHAR(255) DEFAULT NULL,
  createddate TIMESTAMP    NOT NULL DEFAULT current_timestamp(),
  UNIQUE KEY unique_reward (target)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS excluded_event_type (
  type VARCHAR(50) NOT NULL PRIMARY KEY
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
