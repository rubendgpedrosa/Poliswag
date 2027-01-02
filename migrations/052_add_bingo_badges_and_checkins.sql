-- Persistent Community Day Bingo badges (attendance, meetup, finisher, podium)
-- and in-person meetup check-in codes.

CREATE TABLE IF NOT EXISTS bingo_badge (
    guild_id BIGINT NOT NULL,
    event_key VARCHAR(128) NOT NULL,
    user_id BIGINT NOT NULL,
    title VARCHAR(255) NOT NULL,
    month_key VARCHAR(7) NOT NULL,
    featured_dex INT NULL,
    featured_form INT NOT NULL DEFAULT 0,
    tier VARCHAR(24) NOT NULL DEFAULT 'participant',
    rank_pos INT NULL,
    verified_squares INT NOT NULL DEFAULT 0,
    attended_meetup TINYINT(1) NOT NULL DEFAULT 0,
    first_verified_at_ms BIGINT NULL,
    completed_at_ms BIGINT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, event_key, user_id),
    KEY idx_bingo_badge_user (guild_id, user_id),
    KEY idx_bingo_badge_month (guild_id, month_key)
);

CREATE TABLE IF NOT EXISTS bingo_checkin_code (
    code VARCHAR(32) NOT NULL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    event_key VARCHAR(128) NOT NULL,
    title VARCHAR(255) NOT NULL,
    month_key VARCHAR(7) NOT NULL,
    featured_dex INT NULL,
    featured_form INT NOT NULL DEFAULT 0,
    created_by BIGINT NOT NULL,
    expires_at DATETIME NOT NULL,
    active TINYINT(1) NOT NULL DEFAULT 1,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_bingo_checkin_guild (guild_id, active, expires_at)
);
