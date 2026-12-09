/* ---------------------------------------------------------------------------------------------------------------------
The bots stop sharing tables: IreBot asks this bot's local API for the matches, and keeps `!npm` notable players
in its own schema (copied there by IreBot's 0006). In turn, this bot stops referencing IreBot's `irenesbot.tokens`:
removing a streamer is `DELETE /streamer/{twitch_id}` now, instead of the cascade from their token.
--------------------------------------------------------------------------------------------------------------------- */

ALTER TABLE dota2bot.dota_accounts DROP CONSTRAINT IF EXISTS fk_twitch_id;

DROP TABLE IF EXISTS dota2bot.dota_notable_players;

-- 0001_baseline.sql was edited to match (see its header): record its new checksum,
-- otherwise every start warns that an applied migration has changed.
UPDATE dota2bot.schema_migrations
SET checksum = 'be8e217b1397743c822a456873151d89dc7e0ff705f097d864df5d37cf91894e'
WHERE version = 1;
