# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""SQL queries.

All the queries of ``ext.friends`` in one place, so the tables' usage is easy to review.

Notes
-----
``dota_match_players.friend_id`` is the Steam account id of *any* player of a recorded match, not only of the bot's
friends. The friends are the rows whose ``friend_id`` is also in ``dota_accounts``.
"""

from __future__ import annotations

__all__ = (
    "COMPLETE_PENDING_LINK",
    "DELETE_ABANDONED_PENDING_MATCHES",
    "DELETE_EXPIRED_PENDING_LINKS",
    "DELETE_MATCHES_BEYOND_KEPT_LIMIT",
    "DELETE_STALE_LIVE_MATCHES",
    "DELETE_STREAMER_ACCOUNTS",
    "INSERT_HISTORY_MATCH",
    "INSERT_HISTORY_PLAYER",
    "INSERT_MATCH",
    "INSERT_MATCH_PLAYER",
    "RESUME_MATCH",
    "SELECT_ACCOUNT_TWITCH_ID",
    "SELECT_PENDING_LINK",
    "SELECT_PENDING_MATCH_IDS",
    "SELECT_PLAYED_WITH",
    "SELECT_SESSION_MATCHES",
    "SELECT_STREAMER_ACCOUNT",
    "UPDATE_ACCOUNT_LAST_SEEN",
    "UPDATE_HISTORY_ABANDON",
    "UPDATE_MATCH_FAILED",
    "UPDATE_MATCH_OUTCOME",
    "UPDATE_MATCH_STATE",
    "UPSERT_PENDING_LINK",
)

UPDATE_ACCOUNT_LAST_SEEN = "UPDATE dota_accounts SET last_seen = $1 WHERE friend_id = $2;"
SELECT_ACCOUNT_TWITCH_ID = "SELECT twitch_id FROM dota_accounts WHERE friend_id = $1;"

# --- pending links: Steam accounts waiting for their owner to prove they're theirs (`ext.friends.links`) ---

UPSERT_PENDING_LINK = """
    INSERT INTO dota_pending_links (friend_id, twitch_id, created_at) VALUES ($1, $2, $3)
    ON CONFLICT (friend_id) DO UPDATE SET twitch_id = EXCLUDED.twitch_id, created_at = EXCLUDED.created_at;
"""
SELECT_PENDING_LINK = "SELECT twitch_id FROM dota_pending_links WHERE friend_id = $1 AND created_at > $2;"
# The owner has proven the account is theirs: link it, also over an older link to another channel, and make it the
# streamer's current account. Returns the Twitch id, or no rows if there was no pending link that's still valid.
COMPLETE_PENDING_LINK = """
    WITH link AS (
        DELETE FROM dota_pending_links WHERE friend_id = $1 AND created_at > $2 RETURNING friend_id, twitch_id
    )
    INSERT INTO dota_accounts (friend_id, twitch_id, last_seen)
    SELECT friend_id, twitch_id, $3 FROM link
    ON CONFLICT (friend_id) DO UPDATE SET twitch_id = EXCLUDED.twitch_id, last_seen = EXCLUDED.last_seen
    RETURNING twitch_id;
"""
DELETE_EXPIRED_PENDING_LINKS = "DELETE FROM dota_pending_links WHERE created_at <= $1;"

INSERT_MATCH = """
    INSERT INTO dota_matches
    (match_id, start_time, lobby_type, game_mode, live)
    VALUES ($1, $2, $3, $4, $5)
    ON CONFLICT (match_id) DO NOTHING;
"""
INSERT_MATCH_PLAYER = """
    INSERT INTO dota_match_players
    (friend_id, match_id, hero_id, player_slot)
    VALUES ($1, $2, $3, $4)
    ON CONFLICT (friend_id, match_id) DO NOTHING;
"""
# A match with a known outcome is completed for good, whatever the bot still thinks of it in memory.
UPDATE_MATCH_STATE = "UPDATE dota_matches SET live = $1 WHERE match_id = $2 AND outcome IS NULL;"
# A friend came back into a pending match (e.g. reconnected): the lookups made while it was still going don't count.
RESUME_MATCH = "UPDATE dota_matches SET live = $1, failed = 0 WHERE match_id = $2 AND outcome IS NULL;"

SELECT_PENDING_MATCH_IDS = """
    SELECT match_id, failed FROM dota_matches
    WHERE outcome IS NULL AND live = $1 AND failed < $2;
"""
UPDATE_MATCH_FAILED = "UPDATE dota_matches SET failed = failed + 1 WHERE match_id = $1;"
UPDATE_MATCH_OUTCOME = "UPDATE dota_matches SET outcome = $1, live = $3 WHERE match_id = $2;"

# A match we already know as completed only needs its `abandon` flag refreshed.
UPDATE_HISTORY_ABANDON = """
    UPDATE dota_match_players mp
    SET abandon = $3
    FROM dota_matches m
    WHERE m.match_id = mp.match_id AND mp.friend_id = $1 AND mp.match_id = $2 AND m.live = $4;
"""
# A match that is still pending (e.g. the bot has given up looking for its outcome) gets its outcome here.
INSERT_HISTORY_MATCH = """
    INSERT INTO dota_matches
        (match_id, start_time, lobby_type, game_mode, outcome, live)
    VALUES ($1, $2, $3, $4, $5, $6)
    ON CONFLICT (match_id) DO
        UPDATE SET live = $6, outcome = $5;
"""
INSERT_HISTORY_PLAYER = """
    INSERT INTO dota_match_players
    (friend_id, match_id, hero_id, player_slot, abandon)
    VALUES ($1, $2, $3, $4, $5)
    ON CONFLICT (friend_id, match_id) DO
        UPDATE SET abandon = $5;
"""

# Only the friends' matches are ranked, otherwise every opponent would keep their only match "recent" forever.
DELETE_MATCHES_BEYOND_KEPT_LIMIT = """
    WITH ranked AS (
        SELECT mp.match_id,
               ROW_NUMBER() OVER (
                   PARTITION BY mp.friend_id
                   ORDER BY m.start_time DESC, m.match_id DESC
               ) AS rn
        FROM dota_match_players mp
        JOIN dota_matches m ON m.match_id = mp.match_id
        WHERE mp.friend_id IN (SELECT friend_id FROM dota_accounts)
    )
    DELETE FROM dota_matches
    WHERE live = $1
      AND match_id NOT IN (SELECT match_id FROM ranked WHERE rn <= $2);
"""
# A match can't stay live for long. Such rows are leftovers of a restart in the middle of a match,
# which is the only way the bot loses track of a live match.
DELETE_STALE_LIVE_MATCHES = """
    DELETE FROM dota_matches
    WHERE live = $1 AND outcome IS NULL AND start_time < $2;
"""
DELETE_ABANDONED_PENDING_MATCHES = """
    DELETE FROM dota_matches
    WHERE live = $1 AND outcome IS NULL AND failed >= $2 AND start_time < $3;
"""

# --- API: what the other bots ask about a streamer, by their Twitch id ------------------------------------------------

# The account the streamer has been seen on last is the one the bots' commands are about.
SELECT_STREAMER_ACCOUNT = """
    SELECT friend_id, last_seen
    FROM dota_accounts
    WHERE twitch_id = $1
    ORDER BY last_seen DESC NULLS LAST
    LIMIT 1;
"""
# Their matches go with the next clean up, see `DELETE_MATCHES_BEYOND_KEPT_LIMIT`.
DELETE_STREAMER_ACCOUNTS = "DELETE FROM dota_accounts WHERE twitch_id = $1 RETURNING friend_id;"

# The matches of the current gaming session (no gap longer than $4 between them), the newest first.
# $2: `MatchState.Live`, so the match is over; $3: only the matches started after it, e.g. the start of the stream.
SELECT_SESSION_MATCHES = """
    WITH matches AS (
        SELECT
            d.friend_id,
            m.start_time,
            m.lobby_type,
            m.game_mode,
            m.outcome,
            p.player_slot,
            p.abandon,
            p.hero_id,
            LAG(m.start_time) OVER (ORDER BY m.start_time DESC) - m.start_time AS gap_to_newer
        FROM dota_matches AS m
        JOIN dota_match_players AS p ON p.match_id = m.match_id
        JOIN dota_accounts AS d ON d.friend_id = p.friend_id
        WHERE d.twitch_id = $1
          AND m.live > $2
          AND ($3::timestamptz IS NULL OR m.start_time > $3)
    )
    SELECT friend_id, start_time, lobby_type, game_mode, outcome, player_slot, abandon, hero_id
    FROM matches
    WHERE start_time > COALESCE(
        (SELECT MAX(start_time) FROM matches WHERE gap_to_newer > $4),
        '-infinity'::timestamptz
    )
    ORDER BY start_time DESC;
"""

# The players of match $1 whom the streamer $2 (Twitch id) has already met during the gaming session
# (no gap longer than $3 between the matches), with the hero they had back then and how many matches ago it was.
SELECT_PLAYED_WITH = """
    WITH me AS (
        SELECT p.friend_id
        FROM dota_match_players AS p
        JOIN dota_accounts AS a USING (friend_id)
        WHERE p.match_id = $1
          AND a.twitch_id = $2
        LIMIT 1
    ),
    live AS (
        SELECT start_time
        FROM dota_matches
        WHERE match_id = $1
    ),
    history AS (
        SELECT
            m.match_id,
            m.start_time,
            LEAD(m.start_time) OVER (ORDER BY m.start_time) - m.start_time AS gap_to_next
        FROM dota_matches AS m
        JOIN dota_match_players AS p USING (match_id)
        WHERE p.friend_id = (SELECT friend_id FROM me)
          AND (m.failed = 0 OR m.match_id = $1)
          AND m.start_time <= (SELECT start_time FROM live)
    ),
    session_matches AS (
        SELECT
            h.match_id,
            ROW_NUMBER() OVER (ORDER BY h.start_time DESC) - 1 AS matches_ago
        FROM history AS h
        WHERE h.start_time > COALESCE(
            (SELECT MAX(start_time) FROM history WHERE gap_to_next > $3),
            '-infinity'::timestamptz
        )
    )
    SELECT DISTINCT ON (sp.friend_id)
        sp.friend_id,
        sp.hero_id,
        sm.matches_ago
    FROM dota_match_players AS lp
    JOIN dota_match_players AS sp ON sp.friend_id = lp.friend_id
    JOIN session_matches AS sm ON sm.match_id = sp.match_id
    WHERE lp.match_id = $1
      AND lp.friend_id <> (SELECT friend_id FROM me)
      AND sm.matches_ago > 0
    ORDER BY sp.friend_id, sm.matches_ago;
"""
