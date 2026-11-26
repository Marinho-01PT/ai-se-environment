# Deployment: Calendar-App

Run from the project folder (the one containing `src/` and `deploy/`):

```bash
docker compose -f deploy/docker-compose.yml up --build
```

Then open http://127.0.0.1:8000/

- Port 8000 is published on 127.0.0.1 only: NFR-006 requires the app to be reachable only from the local machine: the container binds 0.0.0.0 inside Docker but the port must be published only as 127.0.0.1:8000, so other devices on the network cannot connect.
- Data is kept in the named volume mounted at `/data`.
- Stop with `docker compose -f deploy/docker-compose.yml down` (add `-v` to delete the data volume).

| Variable | Value | Purpose |
|---|---|---|
| `CALENDAR_HOST` | `0.0.0.0` | Bind the Flask server to all interfaces inside the container so the published Docker port can reach it; NFR-006 requires 0.0.0.0 inside the container while publishing only on host loopback. |
| `CALENDAR_PORT` | `8000` | Keep the server listening on port 8000 inside the container, matching the published 127.0.0.1:8000 host port. |
| `CALENDAR_DB_PATH` | `/data/calendar.db` | Store the SQLite calendar database in the persistent named volume mounted at /data, so committed events survive container restarts (NFR-003). |

Run with docker compose up. Publish the service port as 127.0.0.1:8000:8000 and mount a named volume at /data; the container stores /data/calendar.db. The same image uses python -m calendar_app and reads configuration from the CALENDAR_* environment variables.