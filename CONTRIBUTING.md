# Contributing

Changes should preserve the project's paper-first safety model.

## Before submitting a change

1. Keep live trading disabled in the default configuration.
2. Do not add credentials, tokens, account IDs, runtime records, or machine-specific absolute paths.
3. Update `README.md`, `strategy_guide.html`, and the generated PDF when strategy behavior changes.
4. Add or update tests for sizing, timing, recovery, CSV, and broker-payload behavior.
5. Run:

```powershell
.\.venv\Scripts\python.exe -m unittest test_strategy test_websocket_probe -q
.\.venv\Scripts\python.exe .\run_strategy.py --check
```

## Design expectations

- Fail closed when quotes, funds, fills, timing, or position state cannot be verified.
- Keep paper and live behavior visibly separate.
- Record every filled order in the appropriate daily CSV.
- Preserve durable JSON state so CSV files can be rebuilt after interruption.
- Avoid silently weakening exposure, timing, or recovery safeguards.
