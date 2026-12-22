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
- Local dashboard for successful and failed imports and restarting paused imports

## Configuration

Copy [config/config.example.json](config/config.example.json) to `config/config.json` and fill credentials.
Existing configurations can add the cache TTL settings below; missing settings
use the defaults. Restart the service after changing the configuration.

Operator source:

- Operators are resolved on demand via the Träwelling operators API (`traewelling.operators_url`), using its `query=` name filter.
- Results are cached in memory for `traewelling.operators_cache_ttl_seconds` (default: `86400`, i.e. one day).
- Station mappings are cached for `traewelling.station_cache_ttl_seconds` (default: `172800`, i.e. 48 hours). Set either cache TTL to `0` to disable reuse.
- If the query finds nothing, the service falls back to `config/operators.json` (or `traewelling.operators_path`), then to the full operator list, and finally to `default_operator_id` from the user config.
- `default_operator_id` may be an operator UUID (preferred) or a numeric legacy ID.

Environment variables:

- `CONFIG_PATH` (default: `config/config.json`)
- `STATE_DB_PATH` (default: `data/state.db`)
- `DASHBOARD_HOST` (default: `127.0.0.1`)
- `DASHBOARD_PORT` (default: `8080`; set to `0` to disable)
- `DASHBOARD_ORIGIN` (optional exact browser-facing origin, such as `https://dashboard.example.internal`)

## Run with Docker Compose

```bash
docker compose up -d --build
```

Open the dashboard at <http://127.0.0.1:8080/>. Docker Compose publishes it
only on the host's loopback interface. The dashboard has no authentication and
displays user names, journey information, and error messages; do not expose it
to untrusted networks. Failure details also store and display the raw Travelynx
journey/history, generated Träwelling payloads, and any HTTP error response.
These can contain personal data; protect the database and backups accordingly.
Authorization headers and login requests are not captured.

The success count includes previously stored transfers. Failed journeys and
their latest error are recorded from the first run with this dashboard onwards;
older failures cannot be recovered from the database. A failure count is the
number of failed sync attempts for a journey, not the number of HTTP retries.
Once a journey succeeds, it disappears from the failure list. Skipping a journey
does not record a new failure or clear an earlier one. Errors fetching a user's
history are not included. Detailed data is available only for failures recorded
after upgrading; unavailable payloads were not generated before the failure.
Only the latest failure details are retained, and removed after a successful sync.
The expandable failure details span the table and include collapsible JSON trees;
the formatted raw JSON can also be opened for copying.

After three failed sync attempts a journey is paused until **Erneut versuchen**
is clicked on the dashboard. The button resets the current limit but keeps the
failure details and total count; the next attempt happens in a later polling
cycle. Existing failures get three new attempts when upgrading. The restart
button requires a same-origin form token.

For a failed journey, **Bahnhöfe neu suchen & erneut versuchen** clears cached
station mappings from its saved journey details when available and schedules a
new attempt, including for paused journeys. Immediately before that attempt,
the mappings for the freshly fetched journey's origin, destination and route
stops are cleared again and resolved as needed. This also handles older failures
without saved details or changes to the route. The next sync cycle performs the
attempt; any existing HTTP 429 wait still applies.

The station cache maps EVA/IBNR to Träwelling station IDs for the configured
TTL after the last successful lookup, across users and restarts. An expired entry is
removed on its next use and looked up again; cache hits do not extend its
lifetime. Clearing a mapping also affects other journeys using that EVA. The
previously failed payload is kept only as diagnostic information: each retry
builds a new payload from the freshly fetched journey and the station IDs
resolved for that attempt. A fresh lookup may still return the same ID.

By default, the dashboard accepts only `localhost`, `127.0.0.1` or `::1` as
host names. To use a reverse proxy, set its exact browser-facing origin in the
Compose `.env` file, including the scheme and any non-default port:

```text
DASHBOARD_ORIGIN=https://dashboard.example.internal
```

Recreate the service with `docker compose up -d --build`. Configure the proxy
to forward the original `Host` header and serve the dashboard at the root path.
The dashboard still has no authentication; restrict access at the proxy or
network and use HTTPS. Do not expose it directly to untrusted networks.

Träwelling requests may be repeated up to `retry_count` total HTTP attempts
for connection failures and timeouts. HTTP 500 and other non-429 responses are
not retried within the same sync attempt. For HTTP 429, the service waits at
least 60 seconds or the longer `Retry-After` duration before trying again in a
later sync cycle, without blocking the service thread. All imports wait until
that deadline; it persists across restarts and manual resets. A rate-limited
sync still counts toward the three-failure pause.

## Notes

- Operators are resolved by name against the Träwelling operators API and cached for one day by default; the resolved value is the operator UUID.
- Stations are resolved by name and then verified against the EVA/IBNR from travelynx. Träwelling's `identifier_provider=ibnr` lookup is no longer functional, and the EVA is instead matched against the station's `identifiers` (e.g. `de:16073:8010309`).
- If no name result carries the expected EVA, the service searches the bounding box around the coordinates reported by travelynx and matches by EVA there.
- Stations that Träwelling stores without any EVA are matched by exact name within 1 km of the travelynx position.
- If a station cannot be resolved, the journey is retried in later loops until it succeeds or reaches the failure limit.
- Travelynx `no` is sent as a numeric `journeyNumber` only when it is finite and at least 1; otherwise the field is omitted. The line name remains unchanged.
- If creating the trip succeeds but check-in fails, the next sync attempt creates the trip again before retrying check-in.
