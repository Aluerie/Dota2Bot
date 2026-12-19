# `-include`: a fresh clone has no `.env` yet, which only `make scp` needs
-include .env

# Otherwise `make scp` doesn't work, idk.
ifeq ($(OS),Windows_NT)
    SHELL := pwsh.exe
else
    SHELL := pwsh
endif
.SHELLFLAGS := -NoProfile -Command

# SSH destination of the VPS: a `Host` alias from ~/.ssh/config or user@host.
# Override it per command, e.g. make logs VPS=ubuntu@1.2.3.4, or with a VPS environment variable.
VPS ?= vps


.PHONY: run
.SILENT: run
run:
	uv run src/main.py


.PHONY: docker
.SILENT: docker
docker:  # 🐳 Build and run the bot in Docker on the dev machine, against the dev-db (Ctrl+C stops it)
	docker compose -f compose.yml -f compose.dev.yml up --build


.PHONY: ruff
.SILENT: ruff
ruff:  # Run the Ruff's linter
	uv run ruff check
	uv run ruff format --check


.PHONY: ty
.SILENT: ty
ty:  # Run typechecker (ty)
	uv run ty check .


.PHONY: test
.SILENT: test
test:  # Run the tests
	uv run pytest


.PHONY: check
.SILENT: check
check:  # Run both typechecker and linter (simply calls "make ruff" and "make ty")
	Write-Host 'Running "make ruff"' -ForegroundColor Magenta
	make ruff
	Write-Host 'Running "make ty"' -ForegroundColor Magenta
	make ty


.PHONY: update
.SILENT: update
update:  # Update dependencies
	uv lock --upgrade
	uv sync


.PHONY: scp
.SILENT: scp
scp:  # Copy required files into the VPS
	scp .env $(VPS):~/Dota2Bot/.env
