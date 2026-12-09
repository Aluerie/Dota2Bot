# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Router."""

from __future__ import annotations

import contextlib
import datetime as dt
import secrets
from typing import TYPE_CHECKING, Annotated, cast

import steam
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Security, status
from fastapi.security import APIKeyHeader
from steam.ext import dota2
from steam.gateway import ConnectionClosed

from config import env
from core import PendingInvite
from ext.friends import queries
from ext.friends.models import rank_display_name
from shared import clock
from shared.apis import local
from shared.apis.local import MatchState
from shared.concepts import prefixed_logger
from utils import const

if TYPE_CHECKING:
    from collections.abc import Generator

    from steam.ext.dota2.models import User

    from core import Dota2Bot


log = prefixed_logger("🌐")

# Matches further apart than this belong to different gaming sessions (`!wl`, `!played`).
GAMING_SESSION_GAP = dt.timedelta(hours=6)


api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(request: Request, api_key: Annotated[str | None, Security(api_key_header)]) -> None:
    """Reject requests that don't carry the shared secret of the local API."""
    # `compare_digest` takes bytes here, because it only accepts ASCII strings
    if api_key is None or not secrets.compare_digest(api_key.encode(), env.LOCAL_API_KEY.encode()):
        client = request.client.host if request.client else "unknown client"
        log.warning("Rejected {} {} from {}: invalid or missing API key", request.method, request.url.path, client)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key")


router = APIRouter(dependencies=[Depends(require_api_key)])


########################################################################################################################
# HELPERS
########################################################################################################################


def get_bot(request: Request) -> Dota2Bot:
    """Get the bot that runs this API."""
    return cast("Dota2Bot", request.app.bot)


def require_gc_ready(bot: Dota2Bot) -> None:
    """Raise 503 if the bot is not connected to Dota 2 Game Coordinator, which most endpoints depend on."""
    if not bot.is_gc_ready():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="I am reconnecting to Dota 2 Game Coordinator, please wait a bit",
        )


@contextlib.contextmanager
def gc_timeout() -> Generator[None]:
    """Turn Dota 2 Game Coordinator not responding, or Steam disconnecting meanwhile, into an HTTP error."""
    try:
        yield
    except TimeoutError, ConnectionClosed:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Dota 2 Game Coordinator didn't respond in time, please try again",
        ) from None


def steam_timeout() -> HTTPException:
    """Get the error for Steam not responding."""
    return HTTPException(
        status_code=status.HTTP_504_GATEWAY_TIMEOUT,
        detail="Something is wrong, steam didn't respond",
    )


async def fetch_user_by_friend_id(bot: Dota2Bot, friend_id: int) -> User:
    """Fetch a Steam user by their friend id (account id), turning Steam failures into HTTP errors."""
    try:
        id64 = steam.utils.parse_id64(friend_id)
    except steam.InvalidID:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ID",
        ) from None
    try:
        return await bot.fetch_user(id64)
    except TimeoutError, ConnectionClosed:
        raise steam_timeout() from None


async def convert_argument_to_user(bot: Dota2Bot, argument: str) -> User:
    """Fetch a Steam user by anything that identifies them: any kind of Steam ID or a profile url."""
    try:
        try:
            id64 = steam.utils.parse_id64(argument)
        except steam.InvalidID:
            id64 = await steam.utils.id64_from_url(argument)
            if id64 is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Steam User Not Found",
                ) from None
        return await bot.fetch_user(id64)
    except TimeoutError, ConnectionClosed:
        raise steam_timeout() from None


########################################################################################################################
# ENDPOINTS
########################################################################################################################


# --- Steam & Dota 2 ---------------------------------------------------------------------------------------------------


@router.get("/friend/{friend_id}")
async def friend(
    friend_id: Annotated[
        int,
        Path(
            description="Steam friend id (account id)",
            openapi_examples={
                "streamer": {"summary": "A streamer in the friend list", "value": const.IRENE_STEAM_ID32},
                "unknown": {"summary": "Not a friend, should 404", "value": 1},
            },
        ),
    ],
    request: Request,
) -> local.Friend:
    """Get the current state of a streamer from the bot's friend list."""
    bot = get_bot(request)
    require_gc_ready(bot)
    if not bot.friend_index_ready.is_set():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "I have just recently restarted Dota 2 Game Coordinator, "
                "I need some time to gather initial information, please wait a second"
            ),
        )
    streamer = bot.friends_index.get(friend_id)
    if streamer is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="I don't have any friends with such friend_id",
        )

    live = streamer.live_match
    return local.Friend(
        id=streamer.steam.id,
        name=streamer.steam.name,
        is_playing_dota=streamer.is_playing_dota(),
        status=streamer.rich_presence.display_name,
        party=streamer.rich_presence.party_ids,
        rich_presence=str(streamer.rich_presence),
        raw_rich_presence=streamer.rich_presence.raw,
        live_match=local.FriendLiveMatch(
            id=live.id,
            game_mode=live.game_mode,
            lobby_type=live.lobby_type,
            tag=live.tag,
            message=live.message,
            server_steam_id=live.server_steam_id,
            players=[
                local.FriendLiveMatchPlayer(
                    id=player.id,
                    player_slot=player.player_slot,
                    lifetime_games=player.lifetime_games,
                    rank_display_name=player.rank_display_name,
                    hero=player.hero,
                )
                for player in live.players.values()
            ],
            started_at=live.started_at,
            average_mmr=live.average_mmr,
            state=live.state,
        )
        if live is not None
        else None,
    )


async def fetch_minimal_match(bot: Dota2Bot, match_id: int) -> local.MinimalMatch:
    """Fetch minimal information about a finished match, turning the Game Coordinator's failures into HTTP errors."""
    require_gc_ready(bot)
    with gc_timeout():
        try:
            match = await bot.create_partial_match(match_id).minimal()
        except dota2.MatchNotFound:
            # e.g. practice lobbies leave no trace in the match history
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="I can't find such a match in the match history",
            ) from None
    return local.MinimalMatch(
        id=match.id,
        game_mode=match.game_mode,
        lobby_type=match.lobby_type,
        start_dt=match.start_time,
        duration=match.duration,
        outcome=match.outcome,
        radiant_score=match.radiant_score,
        dire_score=match.dire_score,
        players=[
            local.MinimalMatchPlayer(
                id=player.id,
                hero=player.hero,
                kills=player.kills,
                deaths=player.deaths,
                assists=player.assists,
            )
            for player in match.players
        ],
    )


@router.get("/minimal/{match_id}")
async def minimal(match_id: int, request: Request) -> local.MinimalMatch:
    """Get minimal information about a finished match."""
    return await fetch_minimal_match(get_bot(request), match_id)


@router.get("/previous_match/{friend_id}")
async def previous_match(
    friend_id: int,
    request: Request,
    index: Annotated[int, Query(ge=0, lt=20, description="How far to look back: 0 is the latest match")] = 0,
) -> local.PreviousMatch:
    """Get a match from the account's match history."""
    bot = get_bot(request)
    require_gc_ready(bot)
    with gc_timeout():
        matches = list(await bot.create_partial_user(friend_id).match_history())
    if index >= len(matches):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="It seems I can't see this match in the account's match history",
        )
    match = matches[index]
    return local.PreviousMatch(
        id=match.id,
        game_mode=match.game_mode,
        lobby_type=match.lobby_type,
        start_dt=match.start_time,
        duration=match.duration,
        hero=match.hero,
        win=match.win,
        abandon=match.abandon,
    )


@router.get("/profile_card/{friend_id}")
async def profile_card(friend_id: int, request: Request) -> local.ProfileCard:
    """Get the account's Dota 2 rank medal."""
    bot = get_bot(request)
    require_gc_ready(bot)
    with gc_timeout():
        card = await bot.create_partial_user(friend_id).dota2_profile_card()
    return local.ProfileCard(rank_display_name=rank_display_name(card))


@router.get("/steam_user/{friend_id}")
async def steam_user(friend_id: int, request: Request) -> local.SteamUser:
    """Get Steam User Information by their friend_id."""
    user = await fetch_user_by_friend_id(get_bot(request), friend_id)
    return local.SteamUser(id=user.id, name=user.name)


@router.get("/steam_user_convert/{argument:path}", name="path-convertor")
async def steam_user_convert(argument: str, request: Request) -> local.SteamUser:
    """Get Steam User Information by anything that identifies them: any kind of Steam ID or a profile url."""
    user = await convert_argument_to_user(get_bot(request), argument)
    return local.SteamUser(id=user.id, name=user.name)


# --- Streamers (by Twitch id) -----------------------------------------------------------------------------------------


@router.post(path="/accept_invite/")
async def accept_invite(friend_id: int, twitch_id: str, request: Request) -> local.SteamUser:
    """Allow the bot to accept a friend invite from this Steam user for the next few minutes."""
    bot = get_bot(request)
    # checked now, otherwise saving the account fails only once the friend is added
    if not await bot.pool.fetchval(queries.SELECT_TWITCH_ACCOUNT_EXISTS, twitch_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="I don't know such a Twitch account",
        )
    user = await fetch_user_by_friend_id(bot, friend_id)
    bot.pending_invites[user.id] = PendingInvite(clock.utcnow(), twitch_id)
    return local.SteamUser(id=user.id, name=user.name)


@router.get("/streamer/{twitch_id}")
async def streamer(twitch_id: str, request: Request) -> local.StreamerAccount:
    """Get the Steam account the streamer has been seen on last: the one the bots' commands are about."""
    row = await get_bot(request).pool.fetchrow(queries.SELECT_STREAMER_ACCOUNT, twitch_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="There is no steam accounts associated with this twitch channel",
        )
    return local.StreamerAccount(friend_id=row["friend_id"], last_seen=row["last_seen"])


@router.delete("/streamer/{twitch_id}")
async def delete_streamer(twitch_id: str, request: Request) -> list[int]:
    """Forget the streamer's Steam accounts. Returns their friend ids, empty if there were none.

    Their match history goes with the next clean up. They stay in the bot's friend list.
    """
    rows = await get_bot(request).pool.fetch(queries.DELETE_STREAMER_ACCOUNTS, twitch_id)
    friend_ids = [row["friend_id"] for row in rows]
    if friend_ids:
        log.info("Forgot the Steam accounts {} of the Twitch streamer {}", friend_ids, twitch_id)
    return friend_ids


@router.get("/streamer/{twitch_id}/last_game")
async def last_game(twitch_id: str, request: Request) -> local.LastGame:
    """Get the streamer's last finished game."""
    bot = get_bot(request)
    row = await bot.pool.fetchrow(queries.SELECT_LAST_GAME, twitch_id, MatchState.Live)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No last game found: the bot hasn't recorded any streamer's games",
        )
    return local.LastGame(friend_id=row["friend_id"], match=await fetch_minimal_match(bot, row["match_id"]))


@router.get("/streamer/{twitch_id}/session_matches")
async def session_matches(
    twitch_id: str,
    request: Request,
    since: Annotated[dt.datetime | None, Query(description="Only the matches started after this")] = None,
) -> list[local.SessionMatch]:
    """Get the streamer's finished and pending matches of the current gaming session, the newest first."""
    rows = await get_bot(request).pool.fetch(
        queries.SELECT_SESSION_MATCHES, twitch_id, MatchState.Live, since, GAMING_SESSION_GAP
    )
    return [local.SessionMatch.model_validate(dict(row)) for row in rows]


@router.get("/streamer/{twitch_id}/played_with/{match_id}")
async def played_with(twitch_id: str, match_id: int, request: Request) -> list[local.PlayedWith]:
    """Get the players of the match whom the streamer has already played with during the gaming session."""
    rows = await get_bot(request).pool.fetch(queries.SELECT_PLAYED_WITH, match_id, twitch_id, GAMING_SESSION_GAP)
    return [local.PlayedWith.model_validate(dict(row)) for row in rows]
