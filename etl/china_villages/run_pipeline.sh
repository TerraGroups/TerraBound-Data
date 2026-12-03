#!/usr/bin/env bash
set -euo pipefail

# Resource-capped runner on raksmart155 (2 vCPU, 3.3 GiB RAM):
# Keeps CPU <= ~70% (140% of 200%), RAM <= 2500 MiB (~75%), low IO/CPU priority.
UNIT_NAME="${UNIT_NAME:-terrabound-china-etl}"
ARGS="${*:- --resume}"

systemctl reset-failed "$UNIT_NAME" >/dev/null 2>&1 || true

exec systemd-run \
  --unit="$UNIT_NAME" \
  --property=CPUQuota=140% \
  --property=MemoryHigh=2048M \
  --property=MemoryMax=2500M \
  --property=IOWeight=50 \
  --property=Nice=15 \
  --property=StandardOutput=append:/opt/terrabound-china/state/run.log \
  --property=StandardError=append:/opt/terrabound-china/state/run.log \
  /usr/bin/env TERRABOUND_THREADS=1 python3 /opt/terrabound-china/scripts/process_china_villages.py $ARGS
