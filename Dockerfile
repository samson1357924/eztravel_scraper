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
ADD --checksum=sha256:cb6a1080edd2f71fd0cf785d57df479fe67998aa166151f407cb50e50db8fc62 \
    https://github.com/openssl/openssl/releases/download/openssl-4.1.1/openssl-4.1.1.tar.gz openssl.tar.gz
RUN tar -xzf openssl.tar.gz --strip-components=1 \
    && ./Configure shared no-tests -fstack-protector-strong -Wl,-z,relro,-z,now --prefix=/opt/openssl --openssldir=/usr/lib/ssl --libdir=lib \
    && make -j2 build_libs

# OpenSSL 4 changes the ABI. Rebuild both extensions from the exact CPython
# release in the base image. socketmodule.h needs the Bluetooth headers.
RUN apt-get update && apt-get install -y --no-install-recommends libbluetooth-dev && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:56662f9aa410e0477977b21dcda5f81884e5e0083c915e7259d2f4ccde4fb1a8 \
    https://www.python.org/ftp/python/3.15.3/Python-3.15.3.tar.xz /tmp/python.tar.xz
RUN set -eu; \
    test "$PYTHON_VERSION" = 3.15.3; \
    python -m tarfile -e /tmp/python.tar.xz /tmp; \
    mkdir /extensions; \
    suffix="$(python3-config --extension-suffix)"; \
    for pair in _ssl:_ssl _hashlib:_hashopenssl; do \
        gcc -shared -fPIC -DPy_BUILD_CORE_MODULE $(python3-config --cflags) -fstack-protector-strong -Wl,-z,relro,-z,now \
            -I/usr/local/include/python3.15/internal -I/build/include \
            "/tmp/Python-$PYTHON_VERSION/Modules/${pair#*:}.c" \
            -L/build -Wl,-rpath,/opt/openssl/lib -lssl -lcrypto \
            -o "/extensions/${pair%:*}$suffix"; \
    done

FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f
RUN python -c "import sys; sys.exit(sys.version_info[:2] != (3, 15))"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends chromium-headless-shell fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock.txt requirements-v3.lock.txt requirements-browser.lock.txt ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
        -r requirements.lock.txt -r requirements-v3.lock.txt -r requirements-browser.lock.txt \
    && python -m pip check \
    && python -m pip uninstall -y pip \
    && python -c "from zoneinfo import ZoneInfo; ZoneInfo('Asia/Taipei')"

COPY --from=openssl /build/libssl.so.4 /build/libcrypto.so.4 /opt/openssl/lib/
COPY --from=openssl /build/LICENSE.txt /opt/openssl/
COPY --from=openssl /extensions/ /usr/local/lib/python3.15/lib-dynload/

# Docker copies this directory's ownership and mode to a new local volume.
RUN install -d -m 0700 -o 10001 -g 10001 /data
COPY cli_policy.py domain_models.py notification_util.py price_rules.py request_ledger.py \
     sanitize_util.py scraper.py settings_loader.py state_util.py ./
COPY backend/ backend/
COPY scripts/calendar_picker.py scripts/live_calendar.py scripts/
COPY migrations/ migrations/
COPY deploy/worker_health.py deploy/
COPY --from=ui /frontend/dist/ frontend/dist/
# A private checkout (umask 077) can give root-owned sources mode 0600.
# Grant the runtime read/traverse access only inside the application tree.
RUN chmod -R a+rX,go-w /app
USER 10001:10001
RUN python - <<'PY'
import _hashlib
import _ssl
import ctypes.util
import os
import ssl

if ssl.OPENSSL_VERSION.split()[1] != '4.1.1':
    raise SystemExit(f"Unexpected runtime: {ssl.OPENSSL_VERSION}")
if _ssl._OPENSSL_API_VERSION != ssl.OPENSSL_VERSION_INFO:
    raise SystemExit("OpenSSL headers and runtime differ")
if _hashlib.openssl_sha256(b"abc").hexdigest() != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad":
    raise SystemExit("Unexpected _hashlib SHA-256 result")
loaded = {
    path for path in ctypes.util.dllist()
    if os.path.basename(path).startswith(("libssl.so", "libcrypto.so"))
}
if loaded != {"/opt/openssl/lib/libssl.so.4", "/opt/openssl/lib/libcrypto.so.4"}:
    raise SystemExit(f"Unexpected OpenSSL libraries: {loaded}")
context = ssl.create_default_context()
if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname or not context.get_ca_certs():
    raise SystemExit("TLS verification or trusted roots unavailable")
PY
ENTRYPOINT ["sh", "-c", "umask 077; exec \"$@\"", "--"]
CMD ["python", "-m", "backend.api", "--data-dir", "/data", "--dist", "/app/frontend/dist"]
