-- The two oldest tables had no primary key. A numbered column is safe with
-- whatever rows they hold; every reader and writer names its own columns.
-- Re-runnable: with the column there, MariaDB skips the key too.
ALTER TABLE poliswag
  ADD COLUMN IF NOT EXISTS id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY;

ALTER TABLE tracked_quest_reward
  ADD COLUMN IF NOT EXISTS id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY;
