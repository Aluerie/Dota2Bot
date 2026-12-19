/* ---------------------------------------------------------------------------------------------------------------------
Steam accounts that streamers have asked to link to their Twitch channel (`!steam-invite`), waiting for the account
owner to prove it's theirs: with a friend request to the bot, or a Steam chat message if they're friends already.
They used to be kept in memory, so a restart lost them.
--------------------------------------------------------------------------------------------------------------------- */

CREATE TABLE IF NOT EXISTS dota2bot.dota_pending_links (
    friend_id BIGINT PRIMARY KEY, -- steam32 ID (friend ID)
    twitch_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
