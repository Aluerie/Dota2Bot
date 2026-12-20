# 🎮 Dota2Bot

A Steam bot that follows streamers through their Steam friend list and tells what they are doing in Dota 2.
It finds their live matches through the Dota 2 Game Coordinator, inspects them via the Steam Web API,
keeps a short match history in PostgreSQL and exposes everything through a small local HTTP API
for a Twitch bot.

## ⚙️ How it works

* A streamer registers on the website, which calls `POST /accept_invite/`; then they send a friend invite to the bot,
  and the bot accepts it only for the next 10 minutes.
  Someone who becomes the bot's friend in any other way is tracked, but has no account row,
  so their matches are removed from the database by the next clean up.
* Someone who removes the bot from their friend list stops being tracked; their account row stays.
  `DELETE /streamer/{twitch_id}` removes the account rows; the matches go with the next clean up.
* Every 30 seconds the bot asks the Game Coordinator for the game server of each friend, the way the client does
  to spectate a friend. This works while friends appear offline, so they don't have to be green-online in Dota 2.
  Friends whom Steam shows online outside Dota 2 are skipped. No server means the friend is not in a match.
* Matches are polled from the Steam Web API (`GetRealtimeStats`) until all players and heroes are known;
  the players are shown as soon as they are known. A friend among the players is playing, otherwise spectating.
  Matches played by friends are saved into the database together with all their players,
  and the outcome is looked up after the friends leave the match.
  A friend who comes back into the match (e.g. after a disconnect) makes it live again.
* Rich Presence of friends who appear online is a bonus. When it shows them entering or leaving a match,
  the bot checks them at once instead of waiting for the next round. Their lobby gives the match's average MMR,
  and Rich Presence also gives the status text and the party. Steam shows none of it while friends appear offline.
* An hourly sync with the friends' match history fills what the bot has missed and adds the `abandon` flag.

## 🗂️ Layout

| Path | What is there |
|---|---|
| `src/main.py` | Entry point: runs the bot and its API together |
| `src/core/` | The bot class |
| `src/web/` | FastAPI app and routes (`127.0.0.1:8000`) |
| `src/ext/friends/` | Live matches, match history, Rich Presence (`matches`, `models`, `presence`, `queries`, `cog`) |
| `migrations/` | Database schema, applied in order |

## 🔌 API

The API listens on `127.0.0.1:8000` only, and every request has to carry the shared secret in the `X-API-Key` header.
Put the same `DOTA2BOT_API_KEY` into the `.env` of this bot and of every bot that calls it
(`shared.apis.dota2bot.Dota2BotAPI` sends it).

The responses are the Pydantic models of `shared.apis.dota2bot`, so the bot and its client share one contract.
The `/streamer/{twitch_id}/...` routes answer the questions about a streamer's recorded matches
(last game, `!wl` session, `!played`), so other bots don't need to read this bot's tables.
The interactive docs are at `http://127.0.0.1:8000/docs` while the bot runs.

## 📜 Logging

The bot logs with [loguru](https://github.com/Delgan/loguru) (messages use `{}` placeholders, not `%s`).
The libraries' standard `logging` records are routed into loguru too, see `shared.concepts.logs`.
Logs go to the console, which Docker sends to the systemd journal on the VPS (`journalctl -t dota2bot`). Set `LOG_LEVEL=DEBUG` in `.env` to see the debug logs
(any loguru level works, e.g. `TRACE`).
The API doesn't log every request, but it does log the ones rejected for a wrong `X-API-Key`.

## 📦 Setup

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```sh
git clone <repo url>
# the bot installs `shared-bot-utilities` (code shared with my other bots) from a checkout next to its folder
git clone https://github.com/Aluerie/Shared-Bot-Utilities.git ../Shared-Bot-Utilities
cp .env.example .env   # fill in the values
# the bot applies migrations/*.sql to the `dota2bot` schema of DATABASE_URL itself when it starts
make run
```

## 🛠️ Development

```sh
make ruff     # linter and formatter check
make ty       # type checker
make test     # tests
make check    # both
make update   # upgrade the dependencies
```

## 🚀 Deployment

On the VPS the bot runs in Docker, set up by `compose.yml`.
Pushes to `main` run `.github/workflows/deploy.yml`: after the checks, GitHub Actions builds the image on an ARM runner
and pushes it to ghcr.io (`ghcr.io/aluerie/dota2bot`, tagged with the commit), then the VPS pulls it
and recreates the `dota2bot` container, waiting until its healthcheck passes.
To roll back, run an earlier commit's image (see the comment at the top of `compose.yml`).
In dev, `make docker` runs the same image against the dev database (see `compose.dev.yml`).
