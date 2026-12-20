#!/usr/bin/env bash
# Usage: bash scripts/scan_image.sh LOCAL_IMAGE REPORT_DIRECTORY
set -euo pipefail

if [[ $# != 2 || -z $1 || -z $2 ]]; then
    echo 'Usage: scan_image.sh LOCAL_IMAGE REPORT_DIRECTORY' >&2
    exit 2
fi
image=$1
reports=$2

case "$(uname -m)" in
    x86_64|amd64)
        arch=64bit
        digest=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
        ;;
    aarch64|arm64)
        arch=ARM64
        digest=fd74c0251b136a68532f1cdbe38c3a52c2da1b4f11b0b81f643babfbc36ca595
        ;;
    *) echo 'Expected a Linux amd64 or arm64 runner' >&2; exit 2 ;;
esac

# Match Compose smoke's local-only policy, including Docker context precedence.
endpoint=${DOCKER_HOST:-}
if [[ -n ${DOCKER_CONTEXT:-} || -z $endpoint ]]; then
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
fi
if [[ $endpoint != unix:///* ]]; then
    echo 'Expected a local Docker Unix socket' >&2
    exit 2
fi
unset DOCKER_CONTEXT
export DOCKER_HOST="$endpoint"

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p -- "$reports"
# Freeze one local image for both reports. Never fall back to a registry pull.
image_id=$(docker image inspect --format '{{.Id}}' -- "$image")
docker image save --output "$tmp/image.tar" -- "$image_id"

version=0.77.0
archive="trivy_${version}_Linux-${arch}.tar.gz"
curl --fail --show-error --silent --location --retry 3 --proto '=https' \
    "https://github.com/aquasecurity/trivy/releases/download/v${version}/${archive}" \
    --output "$tmp/trivy.tar.gz"
(
    cd "$tmp"
    printf '%s  trivy.tar.gz\n' "$digest" | sha256sum --check -
    tar -xzf trivy.tar.gz trivy
)

scan=("$tmp/trivy" image --input "$tmp/image.tar" --no-progress)
"${scan[@]}" --format cyclonedx --output "$reports/sbom.cdx.json"
# Keep both reports when either independent vulnerability check fails.
trivy_status=0
"${scan[@]}" --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
    --exit-code 1 --format json --output "$reports/scan.json" || {
    trivy_status=$?
    if [[ -s "$reports/scan.json" ]]; then
        "$tmp/trivy" convert --format table "$reports/scan.json" >&2 || echo 'Cannot render Trivy report' >&2
    fi
}
# The Debian packages tracked by Trivy are distinct from Python's OpenSSL.
openssl_version=$(docker run --pull never --rm --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --entrypoint python "$image_id" -I -c \
    'import ssl; print(ssl.OPENSSL_VERSION.split()[1])')
python3 "$(dirname "${BASH_SOURCE[0]}")/scan_openssl.py" "$reports" "$openssl_version"
if ((trivy_status)); then
    exit "$trivy_status"
fi
echo "No fixable HIGH or CRITICAL vulnerabilities found for $image"
