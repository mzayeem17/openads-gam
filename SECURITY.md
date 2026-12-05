# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's private vulnerability reporting ("Report a vulnerability" on the Security tab). You should get a reply within 7 days.

## How OpenAds protects your accounts

- **Read-only by default.** Write tools are not registered unless `OPENADS_ENABLE_WRITES=1`.
- **Dry-run first.** Every write returns a diff and a confirm token. Applying needs a second call with that token, which is tied to the exact change and expires after 10 minutes.
- **Audit log.** Every applied write is appended to `~/.openads/audit.jsonl`.
- **Secrets stay local.** Credentials come only from environment variables or a git-ignored `.env`. Nothing is sent anywhere except the ad platform's own API. No telemetry.

Use a read-only API user wherever the platform supports one.
