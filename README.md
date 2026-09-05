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

- Operators are resolved on demand via the Träwelling operators API (`traewelling.operators_url`), using its `query=` name filter.
- Results are cached in memory for `traewelling.operators_cache_ttl_seconds` (default: `86400`, i.e. one day).
- If the query finds nothing, the service falls back to `config/operators.json` (or `traewelling.operators_path`), then to the full operator list, and finally to `default_operator_id` from the user config.
- `default_operator_id` may be an operator UUID (preferred) or a numeric legacy ID.

Environment variables:

- `CONFIG_PATH` (default: `config/config.json`)
- `STATE_DB_PATH` (default: `data/state.db`)

## Run with Docker Compose

```bash
docker compose up -d --build
```

## Notes

- Operators are resolved by name against the Träwelling operators API and cached for a day; the resolved value is the operator UUID.
- Stations are resolved by name and then verified against the EVA/IBNR from travelynx. Träwelling's `identifier_provider=ibnr` lookup is no longer functional, and the EVA is instead matched against the station's `identifiers` (e.g. `de:16073:8010309`).
- If no name result carries the expected EVA, the service searches the bounding box around the coordinates reported by travelynx and matches by EVA there.
- Stations that Träwelling stores without any EVA are matched by exact name within 1 km of the travelynx position.
- If a station cannot be resolved, that journey is skipped and retried in the next loop.
- If creating the trip succeeds but check-in fails, the service keeps retrying in future cycles until check-in succeeds.
