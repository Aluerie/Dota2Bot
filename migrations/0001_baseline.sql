/* ---------------------------------------------------------------------------------------------------------------------
Baseline: the `dota2bot` schema as it was on prod on 2026-11-26, minus what later migrations dropped from it.

This file was edited on 2026-12-09, when the bots stopped sharing tables: it no longer creates `dota_constants_items`
and `dota_notable_players`, or the foreign key from `dota_accounts.twitch_id` to IreBot's `irenesbot.tokens`.
So an empty database needs nothing but this bot's migrations. 0003 drops those objects on prod
and records this file's new checksum there.
--------------------------------------------------------------------------------------------------------------------- */

/* --- Dota friends ------------------------------------------------------------------------------------------------- */

CREATE TABLE dota2bot.dota_accounts (
    friend_id BIGINT PRIMARY KEY, -- steam32 ID (friend ID)
    twitch_id TEXT NOT NULL,
    last_seen TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE dota2bot.dota_matches (
    match_id BIGINT PRIMARY KEY,
    start_time TIMESTAMPTZ DEFAULT NOW(),
    lobby_type INTEGER NOT NULL,
    game_mode INTEGER NOT NULL,
    outcome INTEGER,
    live INTEGER DEFAULT 1,
    failed INTEGER DEFAULT 0
);

CREATE TABLE dota2bot.dota_match_players (
    friend_id BIGINT,
    match_id BIGINT,
    hero_id INTEGER NOT NULL,
    player_slot INTEGER NOT NULL,
    abandon BOOLEAN,
    PRIMARY KEY (friend_id, match_id),
    CONSTRAINT fk_match FOREIGN KEY (match_id) REFERENCES dota2bot.dota_matches (match_id) ON DELETE CASCADE
);

CREATE INDEX dota_match_players_match_id_idx ON dota2bot.dota_match_players (match_id);
