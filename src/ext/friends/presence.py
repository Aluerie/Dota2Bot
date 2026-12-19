# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Rich Presence.

Parses Steam Rich Presence of Dota 2 for what the bot gets out of it: the status text, the party and the lobby.
The bot finds the friends' matches through the Game Coordinator, which also works when they appear offline.
Rich Presence only tells it when to look sooner, and the lobby gives the average MMR of the match.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Self, override

import steam

from utils.const import SteampyStrEnum

__all__ = (
    "RichPresence",
    "Status",
)

PARTY_MEMBER_RE = re.compile(r"members\s\{\ssteam_id:\s([0-9]+)")


class Status(SteampyStrEnum):
    """Enum describing the "status" field in Steam's Rich Presence.

    Only the statuses that need a nicer name have to be here, the rest is shown as is.
    """

    # MY OWN ADDITIONS
    RichPresenceNone = "#MY_RP_NONE"  # Rich Presence is None
    NoStatus = "#MY_NO_STATUS"  # Somehow "status" field is missing from Rich Presence

    # DOTA_RP
    Idle = "#DOTA_RP_IDLE"
    MainMenu = "#DOTA_RP_INIT"
    Finding = "#DOTA_RP_FINDING_MATCH"
    WaitingForMapToLoad = "#DOTA_RP_WAIT_FOR_MAP_TO_LOAD"
    WaitingToLoad = "#DOTA_RP_WAIT_FOR_PLAYERS_TO_LOAD"
    HeroSelection = "#DOTA_RP_HERO_SELECTION"
    Strategy = "#DOTA_RP_STRATEGY_TIME"
    PreGame = "#DOTA_RP_PRE_GAME"
    Playing = "#DOTA_RP_PLAYING_AS"
    Spectating = "#DOTA_RP_SPECTATING"
    PrivateLobby = "#DOTA_RP_PRIVATE_LOBBY"
    BotPractice = "#DOTA_RP_BOTPRACTICE"  # cSpell: ignore BOTPRACTICE
    Coaching = "#DOTA_RP_COACHING"
    WatchingTournament = "#DOTA_RP_WATCHING_TOURNAMENT"
    CustomGameProgress = "#DOTA_RP_GAME_IN_PROGRESS_CUSTOM"
    CustomGameLobby = "#DOTA_RP_LOBBY_CUSTOM"
    CoopBot = "#DOTA_RP_COOPBOT"  # cSpell: ignore COOPBOT
    WatchingTI = "#DOTA_RP_WATCHING_TI"

    # The bot hasn't met these yet, they are from the list of texts Steam displays for Dota 2
    FindingEvent = "#DOTA_RP_FINDING_EVENT_MATCH"
    FindingYearBeast = "#DOTA_RP_FINDING_YEAR_BEAST_BRAWL"
    OpenSolo = "#DOTA_RP_OPEN_SOLO"
    OpenParty = "#DOTA_RP_OPEN_PARTY"
    BattleCupRegistering = "#DOTA_RP_TOURNEY_REGISTERING"
    BattleCupFinding = "#DOTA_RP_TOURNEY_FINDING_MATCH"
    BattleCupIntermission = "#DOTA_RP_TOURNEY_BETWEEN_GAMES"
    BattleCupProgress = "#DOTA_RP_TOURNEY_GAME_IN_PROGRESS"
    BattleCupPlaying = "#DOTA_RP_TOURNEY_PLAYING_AS"
    PlayerDraft = "#DOTA_RP_PLAYER_DRAFT"
    GameInProgress = "#DOTA_RP_GAME_IN_PROGRESS"
    LeagueProgress = "#DOTA_RP_LEAGUE_MATCH"
    LeaguePlaying = "#DOTA_RP_LEAGUE_MATCH_PLAYING_AS"
    PostGame = "#DOTA_RP_POST_GAME"
    Disconnecting = "#DOTA_RP_DISCONNECT"
    Casting = "#DOTA_RP_CASTING"
    SpectatingWhileFinding = "#DOTA_RP_SPECTATING_WHILE_FINDING"
    WatchingReplay = "#DOTA_RP_WATCHING_REPLAY"
    WatchingTournamentReplay = "#DOTA_RP_WATCHING_TOURNAMENT_REPLAY"

    @property
    def display_name(self) -> str:
        """Chat-send friendly display name. Falls back to the raw status value."""
        return _DISPLAY_NAMES.get(self, self.value)


_DISPLAY_NAMES: dict[Status, str] = {
    Status.RichPresenceNone: "Offline/Invisible",
    Status.NoStatus: "No Status (yet)",
    Status.Idle: "Main Menu (Idle)",
    Status.MainMenu: "Main Menu",
    Status.Finding: "Finding A Match",
    Status.WaitingForMapToLoad: "Waiting For Map to Load",
    Status.WaitingToLoad: "Waiting For Players to Load",
    Status.HeroSelection: "Hero Selection",
    Status.Strategy: "Strategy Phase",
    Status.PreGame: "PreGame",
    Status.Playing: "Playing",
    Status.Spectating: "Spectating",
    Status.PrivateLobby: "Private Lobby",
    Status.BotPractice: "Bot Practice",
    Status.Coaching: "Coaching",
    Status.WatchingTournament: "Watching Tournament",
    Status.CustomGameProgress: "Custom Game",
    Status.CustomGameLobby: "Custom Game Lobby",
    Status.CoopBot: "Coop vs Bots",
    Status.WatchingTI: "Watching TI",
    Status.FindingEvent: "Finding An Event Match",
    Status.FindingYearBeast: "Finding Year Beast Brawl",
    Status.OpenSolo: "Looking For Party Members",
    Status.OpenParty: "In Party Looking For Members",
    Status.BattleCupRegistering: "Registering For Battle Cup",
    Status.BattleCupFinding: "Finding Battle Cup Opponent",
    Status.BattleCupIntermission: "Battle Cup (Intermission)",
    Status.BattleCupProgress: "Playing Battle Cup",
    Status.BattleCupPlaying: "Playing Battle Cup",
    Status.PlayerDraft: "Immortal Draft",
    Status.GameInProgress: "Playing",
    Status.LeagueProgress: "Playing In A Tournament",
    Status.LeaguePlaying: "Playing In A Tournament",
    Status.PostGame: "Post Game",
    Status.Disconnecting: "Disconnecting",
    Status.Casting: "Casting",
    Status.SpectatingWhileFinding: "Finding A Match & Spectating",
    Status.WatchingReplay: "Watching A Replay",
    Status.WatchingTournamentReplay: "Watching A Tournament Replay",
}


@dataclass(slots=True)
class RichPresence:
    """Rich Presence.

    Normally Rich Presence is just a dictionary of data. This adds the parsed status.

    Attributes
    ----------
    raw
        Rich Presence data.
    status
        Parsed "status" field.
    """

    raw: dict[str, str]
    status: Status

    @classmethod
    def from_steam(cls, raw: dict[str, str] | None) -> Self:
        """Create from the raw Rich Presence of a Steam user.

        Parameters
        ----------
        raw
            Rich Presence data of a Steam user. It is ``None`` when the user is offline or invisible.
        """
        data = dict(raw or {})
        if not data:
            return cls(data, Status.RichPresenceNone)
        return cls(data, Status.try_value(data.get("status", Status.NoStatus.value)))

    @override
    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} status={self.status.name}>"

    @property
    def display_name(self) -> str:
        """Chat-send friendly name of what the player is doing."""
        return self.status.display_name

    @property
    def party_ids(self) -> list[int]:
        """Account ids of everyone in the player's party, the player included."""
        # Valve slices a big party string into `party2`
        text = self.raw.get("party", "") + self.raw.get("party2", "")
        return [steam.ID(int(m)).id for m in PARTY_MEMBER_RE.findall(text)]

    @property
    def lobby_id(self) -> int | None:
        """Lobby id of the match the player is playing, ``None`` when there is none.

        It flickers to ``"0"`` for a few seconds when the player quits the match.
        """
        value = self.raw.get("WatchableGameID", "")
        return int(value) if value.isdecimal() and value != "0" else None
