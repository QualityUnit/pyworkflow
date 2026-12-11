# PyWorkflow Dashboard

A web-based monitoring dashboard for PyWorkflow workflows.

## Structure

```
dashboard/
├── backend/           # FastAPI REST API
│   ├── main.py        # Entry point
│   └── app/           # Application code
│       ├── rest/      # REST routes
│       ├── controllers/
│       ├── services/
│       ├── repositories/
│       └── schemas/
│
└── frontend/          # React + Vite UI
    └── src/
        ├── api/       # API client
        ├── features/  # Feature modules
        ├── hooks/     # React Query hooks
        └── routes/    # Page routes
```

## Quick Start

### Backend

```bash
cd dashboard/backend

# Install dependencies with Poetry
poetry install

# Configure the API token (required; the server refuses to start without one)
echo "DASHBOARD_API_TOKEN=$(openssl rand -hex 32)" >> .env

# Run the server
poetry run python main.py

# Or use the script
poetry run dashboard
```

The API will be available at `http://localhost:8585`. Open the UI and sign in with the
value of `DASHBOARD_API_TOKEN`.

For local development only, you can run without a token by setting
`DASHBOARD_INSECURE_NO_AUTH=true`. This works only while `DASHBOARD_HOST` is a loopback
address (the default), accepts only requests from the same machine, and logs a warning
at startup. Requests that arrive through a reverse proxy (with `Forwarded`,
`X-Forwarded-For` or `X-Real-IP` headers) are refused; use a token behind a proxy.

API docs (`/docs`, `/redoc`, `/openapi.json`) are off by default. Set
`DASHBOARD_ENABLE_DOCS=true` to serve them; the API itself still requires the token.

### Frontend

```bash
cd dashboard/frontend

# Install dependencies
npm install

# Run development server
npm run dev
```

The UI will be available at `http://localhost:5173`.

## Configuration

### Backend

Environment variables (prefix with `DASHBOARD_`):

| Variable | Default                     | Description |
|----------|-----------------------------|-------------|
| `DASHBOARD_API_TOKEN` | (none, required)            | Bearer token required on every API route except `/api/v1/health`. At least 32 visible ASCII characters, no spaces. |
| `DASHBOARD_INSECURE_NO_AUTH` | `false`                 | Local development only: no authentication. Refused unless `DASHBOARD_HOST` is a loopback address. |
| `DASHBOARD_ENABLE_DOCS` | `false`                     | Serve `/docs`, `/redoc` and `/openapi.json` |
| `DASHBOARD_STORAGE_TYPE` | `file`                      | Storage backend type |
| `DASHBOARD_STORAGE_PATH` | `./pyworkflow_data`         | Path for file storage |
| `DASHBOARD_HOST` | `127.0.0.1`                 | Server host. Containers set `0.0.0.0`. |
| `DASHBOARD_PORT` | `8585`                      | Server port |
| `DASHBOARD_CORS_ORIGINS` | `["http://localhost:5173", "http://localhost:3000"]` | Allowed CORS origins |

### Frontend

Create `.env` file:

```
VITE_API_URL=http://localhost:8585
```

### Docker

`pyworkflow setup` and `pyworkflow quickstart` generate a random `DASHBOARD_API_TOKEN`
into the `.env` file next to the generated `docker-compose.yml` (an existing token is kept).
The repository's `docker-compose.yaml` expects you to create that `.env` yourself:

```bash
echo "DASHBOARD_API_TOKEN=$(openssl rand -hex 32)" >> .env
docker compose up -d
```

Compose refuses to start the dashboard backend while `DASHBOARD_API_TOKEN` is unset.
Keep `.env` out of version control.

## API Endpoints

All endpoints except the health check require `Authorization: Bearer <DASHBOARD_API_TOKEN>`.
`POST` requests must use `Content-Type: application/json`.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/v1/health` | Health check (no authentication) |
| `GET` | `/api/v1/workflows` | List registered workflows |
| `GET` | `/api/v1/workflows/{name}` | Get a workflow |
| `GET` | `/api/v1/runs` | List workflow runs |
| `POST` | `/api/v1/runs` | Start a workflow run |
| `GET` | `/api/v1/runs/{run_id}` | Get run details |
| `GET` | `/api/v1/runs/{run_id}/events` | Get run events |

```bash
curl -H "Authorization: Bearer $DASHBOARD_API_TOKEN" http://localhost:8585/api/v1/runs
```

## Features

- **Dashboard**: Overview of workflow execution stats
- **Runs List**: Filterable list of all workflow runs
- **Run Detail**: Event timeline, steps, and hooks for each run
- **Workflows List**: All registered workflow definitions
- **Real-time Updates**: Auto-refresh every 5 seconds
- **Dark Mode**: Toggle between light and dark themes
