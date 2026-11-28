# Silva Assist API

FastAPI backend service for Silva Assist.

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

## Getting started

```bash
# Create the virtual environment and install dependencies
uv sync

# Copy the example environment file and adjust as needed
cp .env.example .env

# Run the API in development mode
uv run uvicorn app.main:app --reload
```

## Useful URLs

- API root: http://127.0.0.1:8000/
- Health check: http://127.0.0.1:8000/health
- Interactive docs (Swagger): http://127.0.0.1:8000/docs

## Tests

```bash
uv run pytest
```

## Project layout

```
silva-assist-api/
├── app/
│   ├── main.py              # FastAPI app entrypoint
│   ├── core/
│   │   └── config.py        # settings (env / .env via pydantic-settings)
│   └── api/
│       └── routes/
│           └── health.py    # /health endpoint
├── tests/
│   └── test_health.py       # smoke tests
└── pyproject.toml
```
