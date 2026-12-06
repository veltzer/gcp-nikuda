# Cloud Run image for the nikuda Flask app, built by Cloud Build via
# `gcloud run deploy --source .` (see gcloud_deploy.sh from utils-bash).
# Dependencies come from uv.lock, the single place versions are controlled.
FROM python:3.14-slim

RUN pip install --no-cache-dir uv

WORKDIR /app

# Install dependencies before copying the code so code-only changes reuse
# this layer. --frozen installs exactly what uv.lock pins (and CI tested),
# hash-checked, never a fresh resolve.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# The app resolves src/data and src/static relative to the repo root, so
# preserve the src/ layout under /app.
COPY src ./src
# The deploy stamp is written by gcloud_deploy.sh just before deploying;
# building without it fails on purpose so an unstamped image never ships.
COPY build_info.json ./
# when the image was built (UTC), for /app/version; after the stamp, which
# is new on every deploy, so this layer is never a cached one
RUN date --utc --iso-8601=seconds > build_time

ENV PATH="/app/.venv/bin:$PATH"

# Cloud Run sets PORT; default to 8080 for local `docker run`. One process
# with threads: the service has a single CPU, and each process holds its own
# copy of the Nakdimon model (~240MB with the dictionary) against a 512MiB
# limit. No worker timeout: Cloud Run has its own request timeout and stops
# instances itself.
CMD ["sh", "-c", "exec gunicorn -b :${PORT:-8080} --workers 1 --threads 8 --timeout 0 src.main:app"]
