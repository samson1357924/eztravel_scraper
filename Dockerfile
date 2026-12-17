FROM node:24.24.0-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS ui
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock.txt requirements-v3.lock.txt ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
        -r requirements.lock.txt -r requirements-v3.lock.txt \
    && python -m pip check \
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
