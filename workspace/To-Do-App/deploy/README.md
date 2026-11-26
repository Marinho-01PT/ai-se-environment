# Deployment: To-Do-App

A command-line tool. Run from the project folder (the one containing `src/` and `deploy/`):

```bash
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml run --rm app add 'smoke test'
docker compose -f deploy/docker-compose.yml run --rm app list
```

- Every `run --rm app <arguments>` starts a fresh container that executes
  `python -m todo <arguments>` and is removed afterwards.
- Data is kept in the named volume mounted at `/data`, so it survives between commands.
- Delete the data with `docker compose -f deploy/docker-compose.yml down -v`.

| Variable | Value | Purpose |
|---|---|---|
| `TODO_FILE` | `/data/todo.json` | Overrides the default ~/.todo.json storage path (read by resolve_task_file in todo/__main__.py) so the task file lives in the mounted data volume. |

This is a command-line tool (python -m todo), not an HTTP server: no port is published and no host/port options are passed (the entrypoint accepts none). The start command is the ENTRYPOINT, so `docker compose run --rm app add "milk"` and `docker compose run --rm app list` work. TODO_FILE is the only environment variable the code reads (resolve_task_file) and points the single JSON task file at /data/todo.json inside the named volume; the repository writes atomically (temporary file in the same directory + os.replace), so that directory must be the writable volume and must be owned by the non-root user. The default ~/.todo.json is avoided because the container home directory is not persistent.