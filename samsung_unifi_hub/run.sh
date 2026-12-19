#!/usr/bin/with-contenv bashio
set -e

bashio::log.info "Uruchamianie Samsung Local UniFi Hub v1.2.0..."

mkdir -p /data/samsung_bridge
export DATA_DIR="/data/samsung_bridge"

INGRESS_PATH=$(bashio::addon.ingress_url 2>/dev/null || echo "")
export INGRESS_PATH

bashio::log.info "Ingress URL: ${INGRESS_PATH}"

cd /app
exec python3 -m uvicorn main:app --host 0.0.0.0 --port 8108 --proxy-headers --forwarded-allow-ips "*" --log-level info
