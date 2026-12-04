# Security and privacy

This project connects to a brokerage companion project and therefore must be handled as security-sensitive software.

## Never commit or share

- `.env` files or copied environment-variable dumps
- OAuth access/refresh tokens or `shoonya_token.json`
- Shoonya user IDs, account IDs, API keys, vendor codes, IMEI values, TOTP seeds, or passwords
- unreviewed `runtime/` files, which can contain trade history, timestamps, symbols, and diagnostic details
- browser profiles, screenshots of login pages, or raw API/WebSocket logs

The repository's `.gitignore` excludes sensitive runtime formats but intentionally permits CSV reports. `BUILD_SHARE_PACKAGE.ps1` follows the same rule. CSVs still reveal trade symbols, quantities, prices, and timestamps, so inspect them before publishing an archive or repository.

## Safe defaults

- Paper mode is the documented default.
- `live_trading_enabled` is `false` in the supplied configuration.
- The WebSocket probe and trade exporters are read-only.
- Tests use fakes and temporary directories.

## Reporting a security problem

Do not include real credentials, tokens, account identifiers, or trade records in a public issue. Revoke any exposed broker credential immediately, then report the minimum reproducible technical detail through a private channel chosen by the repository owner.
