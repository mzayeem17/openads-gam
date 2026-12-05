# Contributing

Thanks for helping. A few rules keep this project safe to use on real ad accounts.

## Setup

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

## Rules

1. **No real data.** Never commit client, advertiser, publisher or partner names, IDs, domains, report exports or screenshots. Use the synthetic demo data (fictional names like "Acme Media") for tests and examples.
2. **No secrets.** Credentials only via environment variables or `.env` (git-ignored).
3. **Writes go through the guard.** Any tool that changes an ad server must use `openads_core.guard.WriteGuard`: off by default, dry-run diff, confirm token.
4. **Live tests are opt-in.** Mark them `@pytest.mark.live`; CI never has credentials.
5. **Tool output leads with a verdict**, then the evidence, and flags anything assumed.
6. Conventional commits (`feat:`, `fix:`, `test:`, `docs:`), one branch per feature.
