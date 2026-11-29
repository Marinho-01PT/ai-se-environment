# Deployment: OstschweizLive

Run from the project folder (the one containing `src/` and `deploy/`):

```bash
docker compose -f deploy/docker-compose.yml up --build
```

Then open http://localhost:8000/health

- Port 8000 is published on all interfaces: No requirement restricts the service to the local machine; all REST/WebSocket endpoints are public and read-only (NFR-008), so the port is published normally.
- The app keeps no persistent data.
- Stop with `docker compose -f deploy/docker-compose.yml down` (add `-v` to delete the data volume).

| Variable | Value | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql://ostschweiz_live@postgres:5432/ostschweiz_live` | Postgres DSN used by the API read model; points at the compose postgres service. No password is embedded in the configuration. |
| `REDIS_URL` | `redis://redis:6379/0` | Redis URL used for Pub/Sub fan-out to WebSocket clients; points at the compose redis service. |
| `STATION_CONFIG_PATH` | `/config/stations.json` | Path to the mounted station configuration file containing station id, display name and upstream station id. |

Runs the api mode only. Requires companion postgres and redis services; mount the station config file read-only at /config/stations.json. The API container keeps no local persistent data, so data_dir is null. Uvicorn binds 0.0.0.0:8000.