# 🎮 Dota2Bot

A Steam bot (steam.py) that follows streamers through its friend list and tracks their Dota 2 matches, with a small
FastAPI app on `127.0.0.1:8000` that IreBot calls. How it works and the layout are in [README.md](README.md).
SQL migrations are in `migrations/` (the `dota2bot` schema).
It installs `Shared-Bot-Utilities` from the sibling folder `../Shared-Bot-Utilities` (the `shared` package).

## 🛠️ Commands

- `make check` runs ruff and ty, `make test` runs pytest. Run both before committing:
  the deploy runs them and stops on any failure.
- `tests/test_sql.py` prepares every SQL query against a database built from the migrations. It only runs when
  `SQL_CHECK_POSTGRES` is set; in dev, LalaBot's `dev-db` works (`postgresql://postgres:<password>@localhost:5433/postgres`).
- `make run` starts the bot, `make help` lists the rest (Docker in dev, VPS status and logs).

## 🔌 The API contract

The API's request and response models live in `shared.apis.dota2bot`, not here, so the bot and its client (IreBot)
share them. Changing a route or a model means changing `Shared-Bot-Utilities` too, and checking IreBot still works.

## 🚀 Deploy

A push to `main` deploys (`.github/workflows/deploy.yml`): lint, types and tests, then an arm64 image to
`ghcr.io/aluerie/dota2bot`, then `docker compose up` on the VPS. A broken commit never deploys,
but a passing one goes live right away. CI clones `Shared-Bot-Utilities` from GitHub's `main`,
so push a change there before the bot change that needs it.

## 📐 Conventions

- Commits use [gitmoji](https://gitmoji.dev/): a Unicode emoji, then a short imperative summary,
  e.g. `✨ Add the party to /streamer`, `🐛 Fix spectated matches counted as played`.
- Logging is loguru with `{}` placeholders, not `%s`. Exceptions and their policy live in `shared.errors`.
- Silence a ruff rule by name, not by code: `# ruff: ignore[blind-except]`, not `# noqa: BLE001`.
- Where the bot runs is "dev" (the dev machine, the test Steam account) or "prod" (the VPS, `BOT_ENV=prod`).
  Don't write "at home".
