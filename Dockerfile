FROM node:26.15.0-bookworm-slim@sha256:4a5807762790d6e489c993634938788d597859e636be4c5219f4f3690119ba2f AS ui
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json frontend/.node-version ./
RUN test "$(node -p process.versions.node)" = "$(cat .node-version)"
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.15-slim-bookworm@sha256:d428c3e1e6af4165a84ceffa5ba351be8a15d54566dfc254aea8a94f50378aed
RUN python -c "import sys; sys.exit(sys.version_info[:2] != (3, 15))"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock.txt requirements-v3.lock.txt ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
        -r requirements.lock.txt -r requirements-v3.lock.txt \
    && python -m pip check \
    && python -m pip uninstall -y pip \
    && python -c "from zoneinfo import ZoneInfo; ZoneInfo('Asia/Taipei')"

# Docker copies this directory's ownership and mode to a new local volume.
RUN install -d -m 0700 -o 10001 -g 10001 /data
COPY cli_policy.py domain_models.py notification_util.py price_rules.py request_ledger.py \
     sanitize_util.py scraper.py settings_loader.py state_util.py ./
COPY backend/ backend/
COPY migrations/ migrations/
COPY deploy/worker_health.py deploy/
COPY --from=ui /frontend/dist/ frontend/dist/
# A private checkout (umask 077) can give root-owned sources mode 0600.
# Grant the runtime read/traverse access only inside the application tree.
RUN chmod -R a+rX,go-w /app
USER 10001:10001
ENTRYPOINT ["sh", "-c", "umask 077; exec \"$@\"", "--"]
CMD ["python", "-m", "backend.api", "--data-dir", "/data", "--dist", "/app/frontend/dist"]
