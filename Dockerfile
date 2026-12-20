FROM node:26.15.0-bookworm-slim@sha256:4a5807762790d6e489c993634938788d597859e636be4c5219f4f3690119ba2f AS ui
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json frontend/.node-version ./
RUN test "$(node -p process.versions.node)" = "$(cat .node-version)"
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS openssl
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev make perl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
ADD --checksum=sha256:a2157c2830efdec3788939b00c9b0638306d3f0bbb76dc4832ee503bb397df98 \
    https://github.com/openssl/openssl/releases/download/openssl-3.6.5/openssl-3.6.5.tar.gz openssl.tar.gz
RUN tar -xzf openssl.tar.gz --strip-components=1 \
    && ./Configure shared no-tests --prefix=/opt/openssl --openssldir=/usr/lib/ssl --libdir=lib \
    && make -j2 build_libs

FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f
RUN python -c "import sys; sys.exit(sys.version_info[:2] != (3, 15))"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock.txt requirements-v3.lock.txt ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
        -r requirements.lock.txt -r requirements-v3.lock.txt \
    && python -m pip check \
    && python -m pip uninstall -y pip \
    && python -c "from zoneinfo import ZoneInfo; ZoneInfo('Asia/Taipei')"

COPY --from=openssl /build/libssl.so.3 /build/libcrypto.so.3 /opt/openssl/lib/
COPY --from=openssl /build/LICENSE.txt /opt/openssl/
ENV LD_LIBRARY_PATH=/opt/openssl/lib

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
RUN python - <<'PY'
import ssl
import ctypes.util

if ssl.OPENSSL_VERSION.split()[1] != '3.6.5':
    raise SystemExit(f"Unexpected runtime: {ssl.OPENSSL_VERSION}")
loaded = ctypes.util.dllist()
for library in ("libssl.so.3", "libcrypto.so.3"):
    if f"/opt/openssl/lib/{library}" not in loaded:
        raise SystemExit(f"Missing bundled {library}")
context = ssl.create_default_context()
if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname or not context.get_ca_certs():
    raise SystemExit("TLS verification or trusted roots unavailable")
PY
ENTRYPOINT ["sh", "-c", "umask 077; exec \"$@\"", "--"]
CMD ["python", "-m", "backend.api", "--data-dir", "/data", "--dist", "/app/frontend/dist"]
