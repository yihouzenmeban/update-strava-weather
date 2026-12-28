#!/usr/bin/env bash
# 给 Strava 活动追加 gearaut 风格天气标注的统一命令入口。
# 详细用法见 README.md 或 ./update_strava_weather.sh sync --help。

set +x
set -euo pipefail
umask 077
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

case "${1:-run}" in
  sync) shift; exec python3 "$SCRIPT_DIR/strava_sync.py" "$@" ;;
  list|get|streams|login|auth) exec python3 "$SCRIPT_DIR/strava_api.py" "$@" ;;
  show) DRY_RUN=1 exec python3 "$SCRIPT_DIR/activity_update.py" show ;;
  run|"") exec python3 "$SCRIPT_DIR/activity_update.py" run ;;
  api-usage) exec python3 "$SCRIPT_DIR/api_usage.py" status ;;
  *)
    echo "❌ 未知命令: $1（支持 sync/list/get/streams/login/auth/show/run/api-usage）" >&2
    exit 1
    ;;
esac
