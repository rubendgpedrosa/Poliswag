-- Community Day Bingo: guild settings, scraped theme, player checklists,
-- staff screenshot reviews, tracked cleanup messages and winner archives.

CREATE TABLE IF NOT EXISTS bingo_state (
    id TINYINT NOT NULL PRIMARY KEY,
    scraped_theme_json LONGTEXT NULL,
    last_announced_key VARCHAR(128) NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bingo_config (
    guild_id BIGINT NOT NULL PRIMARY KEY,
    uicons_url VARCHAR(512) NULL,
    type_uicons_url VARCHAR(512) NULL,
    manual_theme_json LONGTEXT NULL,
    staff_role_ids TEXT NULL,
    staff_user_ids TEXT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bingo_entry (
    guild_id BIGINT NOT NULL,
    event_key VARCHAR(128) NOT NULL,
    user_id BIGINT NOT NULL,
    reroll_count INT NOT NULL DEFAULT 0,
    joined_at DATETIME NOT NULL,
    complete_at_ms BIGINT NULL,
    squares_json LONGTEXT NOT NULL,
    meta_json TEXT NULL,
    PRIMARY KEY (guild_id, event_key, user_id),
    KEY idx_bingo_entry_event (guild_id, event_key)
);

CREATE TABLE IF NOT EXISTS bingo_review (
    review_id VARCHAR(16) NOT NULL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    event_key VARCHAR(128) NOT NULL,
    user_id BIGINT NOT NULL,
    stage VARCHAR(16) NOT NULL,
    square_idx INT NOT NULL,
    reason TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'open',
    submitted_at_ms BIGINT NOT NULL,
    channel_id BIGINT NULL,
    message_id BIGINT NULL,
    decided_by BIGINT NULL,
    decided_at DATETIME NULL,
    KEY idx_bingo_review_msg (guild_id, message_id),
    KEY idx_bingo_review_event (guild_id, event_key)
);

CREATE TABLE IF NOT EXISTS bingo_tracked_message (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    event_key VARCHAR(128) NOT NULL,
    channel_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    purge_after DATE NOT NULL,
    KEY idx_bingo_tracked_purge (purge_after)
);

CREATE TABLE IF NOT EXISTS bingo_winner_archive (
    guild_id BIGINT NOT NULL,
    event_key VARCHAR(128) NOT NULL,
    title VARCHAR(255) NOT NULL,
    month_key VARCHAR(7) NOT NULL,
    entrants INT NOT NULL DEFAULT 0,
    placements_json LONGTEXT NOT NULL,
    archived_at DATETIME NOT NULL,
    PRIMARY KEY (guild_id, event_key),
    KEY idx_bingo_archive_month (guild_id, month_key)
);
