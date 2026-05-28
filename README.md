# Travelynx to Traewelling Sync

Python service running in Docker. It periodically:

1. Reads each user's journeys from `https://travelynx.de/history.json`
2. Fetches journey details from `https://travelynx.de/journey/<id>.json`
3. Maps and sends the trip to `https://traewelling.de/api/v1/trips`
4. Creates the check-in at `https://traewelling.de/api/v1/trains/checkin`
5. Stores transferred journey IDs in SQLite to prevent duplicates

## Features

- Multi-user support
- Per-user `travelynx` credentials and `traewelling` token
- Global and per-user start date
- Periodic polling interval
- Station ID lookup cache (`eva`/IBNR -> Tr\u00e4welling station ID)
- Retry support for POST requests
- Persistent state DB (`/data/state.db` in Docker)

## Configuration

Copy [config/config.example.json](config/config.example.json) to `config/config.json` and fill credentials.

Operator source:

- The service first reads operators from `config/operators.json` (or `traewelling.operators_path` in config).
- If the local file is missing or invalid, it falls back to `traewelling.operators_url`.

Environment variables:

- `CONFIG_PATH` (default: `config/config.json`)
- `STATE_DB_PATH` (default: `data/state.db`)

## Run with Docker Compose

```bash
docker compose up -d --build
```

## Notes

- The service tries to resolve operators from local `operators.json` first, then from Tr\u00e4welling operators API, and finally falls back to `default_operator_id` from user config.
- If a station cannot be resolved from EVA/IBNR, that journey is skipped and retried in the next loop.
- If creating the trip succeeds but check-in fails, the service keeps retrying in future cycles until check-in succeeds.
