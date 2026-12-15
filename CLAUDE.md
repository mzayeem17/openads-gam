# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

OpenAds GAM: an MCP server and CLI for Google Ad Manager ad ops (reporting, trafficking QA, pacing, delivery, yield, pricing rules, revenue drops, guarded creation and bulk edits), built on `openads-core`.

## Commands

```bash
uv sync                                              # Python 3.11+, everything pinned in uv.lock
uv run ruff check . && uv run ruff format --check .
uv run mypy src                                      # strict
uv run pytest                                        # live tests are skipped by default (addopts)
uv run pytest tests/test_pacing.py::test_name -q     # one test
uv run pytest --cov --cov-fail-under=80              # what CI runs
uv run pytest -m live                                # opt-in: real network or APIs
uv run openads-gam --help
```

Demo mode needs nothing: `uv run openads-gam tools`, `uv run openads-gam call diagnose_revenue_drop '{}'`, `uv run openads-gam morning`, `uv run openads-gam demo export ./openads-gam-demo` (sample IO and DSP report CSVs), `uv run openads-gam serve --profile adops`.

CI (`.github/workflows/ci.yml`) runs ruff, mypy and pytest with coverage on Python 3.11 to 3.13, plus a `secrets` job that runs the gitleaks CLI over the full history.

Live mode reads `OPENADS_GAM_MODE=live`, `GAM_NETWORK_CODE` and `GAM_SERVICE_ACCOUNT_KEY` (plus optional `GAM_TIMEZONE`, `GAM_CURRENCY`, `GAM_API_BASE_URL`) from the environment or `.env`; see `.env.example`.

The CLI loads the `.env` in the current folder, so a local `.env` set up for live mode also changes what the demo commands above do. Run them with `OPENADS_GAM_MODE=demo` and a throwaway `OPENADS_HOME` when you need clean demo output.

## How the OpenAds packages fit together

`openads-core` is the library; `openads-gam`, `openads-springserve` and `openads-buyside` are products built on it. A product is one `Product(...)` record (`product.py` in each repo) giving its name, platforms, env prefix, server instructions, connector factories (`demo` and `live`), tool modules and optional extra CLI commands. Core supplies the rest: runtime, write guard, cache and rate limiter, shared tools, MCP server and CLI (`serve`, `tools`, `call`, `morning`, `alerts`).

- Tools never call an ad server directly; they call the `Connector` interface (`openads_core/connectors/base.py`) and return unified-model data (`model.py`: money is `{amount, currency}`, rates are fractions, dates are ISO with a stated time zone).
- A tool module is a function `Runtime -> list[ToolSpec]`. Each `ToolSpec` names its groups (`admin`, `adops`, `yield`, `troubleshoot`); persona profiles (`profiles.py`, plus a product's own) expose only the tools in their groups.
- Every result leads with a `verdict`, then the evidence, and flags anything assumed.
- Writes always go through `WriteGuard` (`guard.py`): blocked unless `OPENADS_ENABLE_WRITES=1`, the first call is a dry run that returns a diff and a confirm token (HMAC over the action, 10-minute expiry, single use), and applied writes are appended to a JSONL audit log. Never add a write path that skips it.
- Demo mode is the default and needs no credentials. The synthetic world (`openads_core/connectors/demo/world.py`, documented in `openads-core/docs/demo-dataset.md`) is deterministic: 90 days of GAM and SpringServe data ending on a fixed date, with planted anomalies listed in `PLANTED` so tests can assert the tools find them.
- Settings come from environment variables and a git-ignored `.env` in the working directory (`config.py`). `OPENADS_<PRODUCT>_MODE` (or `OPENADS_MODE`) picks `demo` or `live`.

## GAM specifics

- `product.py` assembles the product; `tools.py` holds the GAM tool module; `pacing.py`, `qa.py`, `yield_analysis.py`, `forecast.py`, `refresh.py` and `writes.py` hold the logic behind those tools and work on any connector, demo or live.
- `live.py` is the live connector: Ad Manager API v1 (REST) for reports and entities (create a hidden report, run it, poll, fetch rows page by page, cache the rows), and SOAP for forecasts. `auth.py` mints service-account tokens. `vocab.py` maps GAM dimensions and metrics to the unified model.
- `writes.py` builds `WriteAction`s with deterministic ids, so a dry run and its apply describe the same change. `live_writes.py` applies them over REST, and only after the guard has checked the confirm token and the connector was built with writes allowed.
- `fixtures.py` exports demo files (IO sheet, DSP report) that match the demo world.

The products depend on core through `[tool.uv.sources]` pinned to a core git tag. A change in core reaches a product only after core is tagged and the product's pin and `uv.lock` are updated (`uv lock --upgrade-package openads-core`).

## Rules that shape the code

- All demo and test data is synthetic with fictional names ("Acme Media", "Northwind Video"). Never add real client, advertiser, publisher or partner names, IDs, domains or report exports.
- Tests that hit real APIs are marked `@pytest.mark.live` and need credentials in `.env`; CI never has credentials.
- Live connectors go through the core rate limiter and SQLite report cache (`cache.py`). SpringServe allows 240 requests/min per account, 10/min on the reporting endpoint and 3/min for reports by domain or app bundle; GAM quotas are shared with the UI.

## Releasing

The version lives in `pyproject.toml`, `src/openads_gam/__init__.py` (`__version__`) and `uv.lock`; bump all of them together. Releases are tagged `vX.Y.Z` with a GitHub release, then published to PyPI as `openads-gam`. Publishing needs the owner's approval.
