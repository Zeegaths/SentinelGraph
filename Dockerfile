FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY sentinel ./sentinel
COPY transform ./transform
COPY ui ./ui
EXPOSE 8000 8001
# Build the dbt models (views + OFAC seed), then serve the API and dashboard
CMD ["sh", "-c", "cd transform && uv run --project .. dbt build --profiles-dir . && cd .. && uv run uvicorn sentinel.api:app --host 0.0.0.0 --port 8000"]
