#!/usr/bin/env bash
set -euo pipefail
bundle_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ "${1:-}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || {
  echo 'A trusted UTC timestamp from the installation PC is required.' >&2
  exit 1
}

# Clock and outbound HTTPS must work before stopping the previous executor.
# This preparation never imports ROS or publishes motor commands.
source_env="$bundle_dir/edge.env"
options=()
if [[ "${2:-}" == "--installed-env" ]]; then
  source_env=/etc/rony-edge/edge.env
  options+=(--installed-env)
  if systemctl is-active --quiet rony-edge.service || systemctl is-active --quiet rony-agent.service; then
    echo 'Cancela la clasificación, espera el tramo en curso y detén el agente antes de actualizar por SSH.' >&2
    exit 1
  fi
  # The previous service has only been stopped, and its files are still in place.
  trap 'echo "Falló la comprobación previa; reiniciando el agente instalado." >&2; sudo systemctl start rony-edge.service' ERR
fi
sudo python3 "$bundle_dir/network_check.py" --env-file "$source_env" --sync-clock "$1" --notebook
settings="$(sudo python3 - "$source_env" <<'PY'
from pathlib import Path
import sys

for line in Path(sys.argv[1]).read_text().splitlines():
    key, separator, value = line.partition('=')
    key = key.strip()
    if separator and key in ('RONY_CAMERA_URL', 'RONY_ROS_SETUP', 'RONY_ROS_PYTHON'):
        value = value.strip()
        if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
            value = value[1:-1]
        print(key + '=' + value)
PY
)"
while IFS= read -r setting; do
  if [[ -n "$setting" ]]; then
    export "$setting"
  fi
done <<< "$settings"
bash -ic '
  set -e
  if [[ -n "${RONY_ROS_SETUP:-}" ]]; then source "$RONY_ROS_SETUP"; fi
  exec "${RONY_ROS_PYTHON:-python3}" "$1/run_edge.py" --check --notebook --profile "$1/rony_profile.json" --model-dir /home/hiwonder/rony-model-check
' preflight "$bundle_dir"
trap - ERR
sudo bash "$bundle_dir/install.sh" "${options[@]}"
systemctl is-active rony-edge
