#!/usr/bin/env bash
set -euo pipefail

ARGS=("$@")
if [[ ${#ARGS[@]} -eq 0 ]]; then
  ARGS=("--resume")
fi

systemctl reset-failed terrabound-china-repair >/dev/null 2>&1 || true

exec systemd-run \
  --unit=terrabound-china-repair \
  --property=CPUQuota=140% \
  --property=MemoryHigh=1800M \
  --property=MemoryMax=2300M \
  --property=IOWeight=50 \
  --property=Nice=15 \
  --property=StandardOutput=append:/opt/terrabound-china/state/repair.log \
  --property=StandardError=append:/opt/terrabound-china/state/repair.log \
  /usr/bin/env TERRABOUND_THREADS=1 python3 /opt/terrabound-china/scripts/repair_and_verify_fgb.py "${ARGS[@]}"
