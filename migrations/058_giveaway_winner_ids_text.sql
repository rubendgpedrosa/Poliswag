-- Migration 058
-- `!sorteio` aceita até 20 vencedores: 20 ids do Discord numa lista JSON
-- ocupam 420 caracteres e não cabiam em VARCHAR(400). As outras listas de
-- `giveaway` já são TEXT.
ALTER TABLE giveaway MODIFY COLUMN winner_ids TEXT NULL;
