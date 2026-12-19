# Docker

All Docker-related files live in `docker/`. The Compose stack runs the ASP.NET API, the nginx-served SPA, a self-built PostgreSQL 18 with Apache AGE and pgvector, RabbitMQ, the Celery worker and Beat, plus a one-shot Python schema initializer. PostgreSQL is provided by the Compose `postgres` service and is shared by all services.

## Configuration

### Dockerfiles

Build context for every image is the repository root (`context: ..`).

| Dockerfile                           | Base images                                                                                | Notes                                                                                                                                                                                              |
| ------------------------------------ | ------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `docker/Dockerfile.api`              | `mcr.microsoft.com/dotnet/sdk:10.0` build → `mcr.microsoft.com/dotnet/aspnet:10.0` runtime | `dotnet publish --configuration Release --output /app/publish`; `EXPOSE 5087`; `ENTRYPOINT ["dotnet", "GraphPlatform.Api.dll"]`; runs as `app` user                                                |
| `docker/Dockerfile.ingestion-worker` | `python:3.14-slim` + `ghcr.io/astral-sh/uv:0.14.0`                                        | Copies `src/common/`, `src/ingestion-worker/`, `configs/local.yaml`, `docker/init_python_schema.py`; `uv sync --locked --no-dev`; default `CMD celery worker` (overridden per service)             |
| `docker/Dockerfile.agent-runtime`    | `python:3.14-slim` + `ghcr.io/astral-sh/uv:0.14.0`                                        | Copies `src/common/`, `src/agent-runtime/`, `configs/local.yaml`; `CMD ["agent-runtime"]`. Buildable developer smoke-test image, not started by Compose (no HTTP server)                           |
| `docker/Dockerfile.frontend`         | `node:24-alpine` build → `nginx:alpine` runtime                                            | `npm ci` + `npm run build`; `VITE_APP_NAME` baked at build time, API URL/upload limit rendered at runtime by `docker-entrypoint.sh` into `/config.js` from `FRONTEND_*`; serves `/usr/share/nginx/html/` with `docker/nginx.conf` SPA fallback (`try_files $uri $uri/ /index.html`); `EXPOSE 80` |
| `docker/postgres/Dockerfile`         | `postgres:18.7-trixie` build → `postgres:18.7-trixie` runtime                              | Compiles Apache AGE 1.8.0 (PG18) and pgvector 1.0.0 from their official sources into a staging `DESTDIR`; runtime copies only the compiled libraries/SQL and the `init/` scripts. See `docker/README.md` |

### `.dockerignore`

One file per Dockerfile (`docker/Dockerfile.<name>.dockerignore`, and `docker/postgres/Dockerfile.dockerignore` for the `postgres` image). All five are currently identical:

```text
**/.git
**/.venv
**/node_modules
**/bin
**/obj
**/TestResults
**/__pycache__
**/*.pyc
data
src/api/GraphPlatform.Api/appsettings.Development.json
```

### Environment variables

Copy `docker/.env.example` to `docker/.env` (gitignored via `docker/.gitignore`) and fill it in. Do not commit `docker/.env`.

```sh
cp docker/.env.example docker/.env
```

| Variable                                                                                                                                     | Used by                                                    | Notes                                                                                       |
| -------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `PGHOST` (default `postgres`), `PGPORT` (default `5432`), `PGDATABASE`, `PGUSER`, `PGPASSWORD`                                              | `postgres`, `python-schema-init`, `ingestion-worker`, `ingestion-beat` | Credentials for the Compose PostgreSQL 18 + AGE + pgvector service; also fed to the service's `POSTGRES_*` variables                 |
| `POSTGRES_HOST_PORT` (default `5432`)                                                                                                        | `postgres` (host port mapping)                             | Host-only port the database is published on (`127.0.0.1`); containers always use `postgres:5432`                          |
| `API_PG_CONNECTION_STRING`                                                                                                                   | `api` (`ConnectionStrings__PgConnectionString`)            | Same database as `PG*` above, Npgsql format; host is the Compose service name `postgres`                                    |
| `JWT_SIGNING_KEY`                                                                                                                            | `api` (`Jwt__SigningKey`)                                  | At least 32 characters                                                                      |
| `RABBITMQ_USER` (default `graphplatform`), `RABBITMQ_PASSWORD`                                                                               | `rabbitmq`, `ingestion-worker`, `ingestion-beat`           | URI-safe alphanumeric only; embedded in `RABBITMQ_URL=amqp://<user>:<pass>@rabbitmq:5672//` |
| `CORS_ALLOWED_ORIGIN` (default `http://localhost:8080`)                                                                                      | `api` (`Cors__AllowedOrigins__0`)                          | Browser-visible frontend origin                                                             |
| `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `OLLAMA_API_KEY`                                                                     | `python-schema-init`, `ingestion-worker`, `ingestion-beat` | Secrets referenced by `configs/local.yaml`                                                  |
| `FRONTEND_APP_NAME` (default `GraphForge`), `FRONTEND_API_BASE_URL` (default `http://localhost:5087`), `FRONTEND_MAX_UPLOAD_BYTES` (default `104857600`) | `frontend` runtime                                          | Rendered into `/config.js` at container start; changing them needs only a container restart |
| `VITE_APP_NAME` (default `GraphForge`)                                                                                                     | `frontend` build arg                                        | Build-time static `<title>` fallback only                                                   |

Fixed (not overridable via `.env`): `ASPNETCORE_ENVIRONMENT=Production`, `ASPNETCORE_URLS=http://+:5087`, `Storage__Provider=filesystem`, `Storage__FileSystem__Root=/data/storage`, `INGESTION_CONFIG_PATH=/app/configs/local.yaml`.

### Ports

| Host → container           | Service                           |
| -------------------------- | --------------------------------- |
| `5672:5672`, `15672:15672` | `rabbitmq` (AMQP + management UI) |
| `127.0.0.1:${POSTGRES_HOST_PORT:-5432}:5432` | `postgres` (host access for migrations/dev tools) |
| `5087:5087`                | `api`                             |
| `8080:80`                  | `frontend`                        |

`python-schema-init`, `ingestion-worker`, `ingestion-beat` publish no ports.

### Volumes

| Volume / mount                                     | Purpose                                                                                  |
| -------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `../data/volumes/postgres:/var/lib/postgresql`   | PostgreSQL 18 data (bind mount). PG18's `PGDATA` is `/var/lib/postgresql/18/docker`, so the mount is the parent directory, not `/data` |
| `../data/volumes/rabbitmq:/var/lib/rabbitmq`    | RabbitMQ persistence (bind mount)                                                        |
| `../data/volumes/storage:/data/storage`          | Object storage, shared by `api`, `python-schema-init`, `ingestion-worker` (bind mount)   |
| `../configs/local.yaml:/app/configs/local.yaml:ro` | Worker/Beat/schema-init config; edits need no image rebuild                              |
| Beat `--schedule=/tmp/celerybeat-schedule`         | Ephemeral; recreated with the container                                                  |

### Networks

No custom networks are defined; all services use the Compose default network. The API, schema initializer, worker and Beat reach PostgreSQL at hostname `postgres:5432`; the worker and Beat reach RabbitMQ at hostname `rabbitmq:5672`.

## Build

Run from the repository root:

```sh
# Build all images
docker compose --env-file docker/.env -f docker/compose.yaml build

# Rebuild just the frontend (required after any VITE_* change)
docker compose --env-file docker/.env -f docker/compose.yaml build frontend

# Build and start in one step
docker compose --env-file docker/.env -f docker/compose.yaml up --build
```

## Services

| Compose service      | Image                                                                                                 | Purpose                                                                                                                                                          |
| -------------------- | ----------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `postgres`           | Built from `docker/postgres/Dockerfile`                                                               | PostgreSQL 18.7 + Apache AGE 1.8.0 + pgvector 1.0.0; bind mount `data/volumes/postgres`; `pg_isready` healthcheck; published on `127.0.0.1:${POSTGRES_HOST_PORT}`  |
| `rabbitmq`           | `rabbitmq:4.4-management-alpine`                                                                        | Celery broker; management UI on `:15672` with healthcheck (`rabbitmq-diagnostics ping`)                                                                          |
| `api`                | Built from `Dockerfile.api`                                                                           | ASP.NET management API on `:5087`                                                                                                                                |
| `api-migrations`    | Built from `Dockerfile.api`                                                                            | One-shot `dotnet GraphPlatform.Api.dll --migrate` EF migration runner; `restart: "no"` |
| `redis`              | `redis:8.12-alpine`                                                                                    | API read-cache and worker invalidation; healthchecked |
| `python-schema-init` | Built from `Dockerfile.ingestion-worker`, `command: python /app/docker/init_python_schema.py`         | One-shot initializer (`docker/init_python_schema.py`): creates Python-owned tables (`Base.metadata.create_all`) and per-model embedding indexes; `restart: "no"` |
| `ingestion-worker`   | Same image, `command: celery -A ingestion_worker.celery_app worker -Q q.ontology,q.entity,q.graph,q.embedding` | Executes ingestion jobs from the four stage queues (never retry/DLQ queues directly) |
| `ingestion-beat`     | Same image, `command: celery -A ingestion_worker.celery_app beat --schedule=/tmp/celerybeat-schedule` | Celery Beat dispatcher (claims queued jobs, publishes tasks)                                                                                                     |
| `frontend`           | Built from `Dockerfile.frontend`                                                                      | nginx-served SPA on `:8080`; calls the API at runtime `FRONTEND_API_BASE_URL` (rendered into `/config.js`) |

`agent-runtime` has a Dockerfile but no Compose service.

## Compose

Key points in `docker/compose.yaml` (`name: graph-platform`):

- `ingestion-worker` and `ingestion-beat` wait for `rabbitmq: service_healthy` and `python-schema-init: service_completed_successfully` via `depends_on`.
- `api` and `python-schema-init` wait for `postgres: service_healthy`.
- `frontend` has a plain `depends_on: [api]` (start order only).
- `restart: unless-stopped` on the long-running services; `python-schema-init` and `api-migrations` are one-shot (`restart: "no"`).
- Worker and Beat mount `configs/local.yaml` read-only, so config edits apply on container restart without a rebuild.
- Compose runs EF migrations through the one-shot `api-migrations` service before `api` starts; `DATABASE__AUTOMIGRATE` is also set on `api`. To apply migrations manually from the host (reaching postgres on `localhost:${POSTGRES_HOST_PORT}`), run:

```sh
docker compose --env-file docker/.env -f docker/compose.yaml up -d postgres
set -a; . docker/.env; set +a
ConnectionStrings__PgConnectionString="Host=localhost;Port=${POSTGRES_HOST_PORT:-5432};Database=${PGDATABASE};Username=${PGUSER};Password=${PGPASSWORD}" \
  dotnet ef database update --project src/api/GraphPlatform.Api
```

Validate the resolved config without starting anything:

```sh
docker compose --env-file docker/.env -f docker/compose.yaml config
```

## How to Run

Prerequisites: Docker with Compose and a filled-in `docker/.env`. The full stack runs migrations in the `api-migrations` container; the .NET 10 SDK is only needed for host-side development commands.

```sh
# 1. Configure
cp docker/.env.example docker/.env
# edit docker/.env: PG*, POSTGRES_HOST_PORT, API_PG_CONNECTION_STRING (same DB), JWT_SIGNING_KEY, RabbitMQ, provider keys

# 2. Build and start (foreground; api-migrations applies EF migrations automatically)
docker compose --env-file docker/.env -f docker/compose.yaml up --build

# 3. Or start detached
docker compose --env-file docker/.env -f docker/compose.yaml up --build -d

# Stop (keeps volumes)
docker compose --env-file docker/.env -f docker/compose.yaml down

# Restart one service
docker compose --env-file docker/.env -f docker/compose.yaml restart ingestion-worker

# Follow logs
docker compose --env-file docker/.env -f docker/compose.yaml logs -f api ingestion-worker ingestion-beat
```

Endpoints: frontend <http://localhost:8080>, API <http://localhost:5087>, RabbitMQ UI <http://localhost:15672>.

## Common Commands

| Task                             | Command                                                                                    |
| -------------------------------- | ------------------------------------------------------------------------------------------ |
| Validate resolved Compose config | `docker compose --env-file docker/.env -f docker/compose.yaml config`                      |
| Build all images                 | `docker compose --env-file docker/.env -f docker/compose.yaml build`                       |
| Start (foreground)               | `docker compose --env-file docker/.env -f docker/compose.yaml up --build`                  |
| Start (detached)                 | `docker compose --env-file docker/.env -f docker/compose.yaml up --build -d`               |
| List services                    | `docker compose --env-file docker/.env -f docker/compose.yaml ps`                          |
| Follow logs (all / one service)  | `docker compose --env-file docker/.env -f docker/compose.yaml logs -f` / `... logs -f api` |
| Restart a service                | `docker compose --env-file docker/.env -f docker/compose.yaml restart ingestion-worker`    |
| Stop (keep volumes)              | `docker compose --env-file docker/.env -f docker/compose.yaml down`                        |
| Start only PostgreSQL            | `docker compose --env-file docker/.env -f docker/compose.yaml up -d postgres`               |
| Verify AGE and pgvector          | `docker compose --env-file docker/.env -f docker/compose.yaml exec postgres psql -U "$PGUSER" -d "$PGDATABASE" -c "SELECT extname, extversion FROM pg_extension WHERE extname IN ('age','vector');"` |
