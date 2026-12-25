-- One registry of scanned areas, so adding an area is a row here plus its
-- Dragonite area, never a code change. Every reader (quests, shiny, hundo,
-- scanner status, public text) follows this table; active = 0 means "not
-- scanned yet" and is ignored by every reader. The seed uses INSERT IGNORE
-- on purpose: a replay must not reset a row the owner has activated/edited.
CREATE TABLE IF NOT EXISTS scan_area (
  area_key       VARCHAR(32) NOT NULL PRIMARY KEY,
  label          VARCHAR(64) NOT NULL,
  dragonite_area VARCHAR(64) NOT NULL,
  poracle_area   VARCHAR(64) NOT NULL,
  alert_role     VARCHAR(64) NOT NULL,
  sort_order     SMALLINT    NOT NULL,
  active         TINYINT(1)  NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT IGNORE INTO scan_area
  (area_key, label, dragonite_area, poracle_area, alert_role, sort_order, active)
VALUES
  ('leiria',     'Leiria',        'Leiria',     'leiria',       'AlertasLeiria',   1, 1),
  ('marinha',    'Marinha Grande', 'MarinhaGrande', 'marinhagrande', 'AlertasMarinha', 2, 1),
  ('batalha',    'Batalha',       'Batalha',    'batalha',      'AlertasBatalha',  3, 0),
  ('portodemos', 'Porto de Mós',  'PortoDeMos', 'portodemos',   'AlertasPortoDeMos', 4, 0),
  ('moita',      'Moita',         'Moita',      'moita',        'AlertasMoita',    5, 0);

-- Per-player alert areas for shiny predictions, replacing the two flags it
-- was split between (alert_leiria, alert_marinha). The one-time copy of those
-- flags is gone: on a replay it undid a player's later choice of Leiria only.
ALTER TABLE shiny_link
  ADD COLUMN IF NOT EXISTS alert_areas SET('leiria','marinha','batalha','portodemos','moita')
    NOT NULL DEFAULT 'leiria';

-- The key list of every per-player area SET is in migration 046, once: a
-- shorter list here would remove the later keys again on each start.
