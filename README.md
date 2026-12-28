# Syntrix monitoring service

Use a Windows PowerShell terminal in backend-python with Python 3.12. The existing workspace already has a virtual environment. For a new checkout run

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

Run with a local mock database first. Confirm DATABASE_URL points to the intended database before migrations.

```powershell
.\.venv\Scripts\python -m alembic upgrade head
.\.venv\Scripts\python db.py
.\.venv\Scripts\python main.py
```

Open http://127.0.0.1:5001/ready and /docs. Keep one process, without reload. Run tests in a second terminal with `.\.venv\Scripts\python -m pytest -q`. Browser tests launch a separate temporary database. The fixed synthetic price generator is in feed.py. The current mock candle varies with time. See API_CONTRACT.md and STRATEGY.md.

## Supabase and JustMarkets

Use a dedicated Supabase database. Only the backend needs its PostgreSQL URI. Set DATABASE_URL in the ignored .env to the direct or session pooler URI from Connect. Use a URL-encoded password, port 5432 and the project-specific username supplied there. See .env.example. Set PGSSLMODE=verify-full with PGSSLROOTCERT pointing to the trusted CA file for verified TLS. The default requires encryption. The private syntrix schema must stay outside exposed Data API schemas. The migration role needs create-schema privileges. Take a backup first and run the migration and seed commands against the intended project. Never mix mock and live records. A live switch should use a separate database.

Log into the intended local terminal before setting MARKET_DATA_MODE=mt5. Verify MT5_TERMINAL_PATH and EURUSD.m, GBPUSD.m, US100.std for NAS100 and US500.std. Restart the backend. Compare quotes, M1 and M15 boundaries, tick sizes and final candle extrema with the terminal during an active session. Verify /ready and each symbol before using notifications. MT5 access is read-only. Missing history, mismatched chart basis, uncertain ordering or unverified expiry may leave setups in review. Exact intrabar timing cannot be recovered from OHLC alone. Unknown market gaps are treated conservatively. No broker session calendar is configured.

## Operations

The Python launcher reads API_PORT from the environment or .env and defaults to 5001. If you invoke Uvicorn directly, pass `--host 127.0.0.1 --port 5001 --workers 1`. An active ngrok tunnel forwarding to this port exposes all three workspaces, account-derived estimates and journal mutations without login. Only do this after authorizing public access. Use the actual frontend origin in FRONTEND_ORIGINS. CORS does not secure these records. Verify HTTPS health and WSS heartbeat from the public frontend after an authorized rollout. Check market-data sharing rights before showing broker data to others.

After reboot, check terminal login, connectivity, system clock, sleep settings, database and worker health. Keep the PC awake. A browser can be closed while the worker runs. Offline time is recoverable only within available history. Review stale and ambiguous setups manually. Inspect rotating syntrix.log for feed or transaction errors. Reconnect after database recovery and confirm the event timeline. Monitor storage and keep encrypted backups of the private schema, including alembic_version. Restore a backup into an isolated project first, verify workspace counts and event sequence, then point the stopped backend to the restored database. CSV exports alone cannot restore checkpoints.

No public deployment or real transaction is required for testing.

## Workspace journals

Owner, Ajith and Malai can each record trades. Run Alembic upgrade head to enable v2 before starting the updated service. Back up the database first. The journal_images table stores JPEGs by entry ID. Include this table in backups. The owner risk endpoint remains separate. Screenshots are accessible to anyone who knows the relevant workspace URL.

Asterix adds a separate M1 strategy version. Run the idempotent db.py seed after upgrading an existing database. Earlier setups default to M15.

### MT5 clock

Set MT5_UTC_OFFSET_MINUTES to the signed difference between the raw MT5 tick timestamp and UTC in minutes. Leave it at 0 for UTC feeds. A broker clock two hours ahead requires 120. Verify against actively changing quotes after broker clock changes and restart after editing. The offset is fixed across replay history. Avoid replay across an offset change without checking the timestamps.
