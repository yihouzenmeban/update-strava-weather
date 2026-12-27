#!/usr/bin/env python3
"""Compare offline sync and reorder wall time and outputs against a Git revision."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ("cached", "single", "batch", "trail", "reorder", "history")
HISTORY_PAGE_SIZE = 200

# Keep the fake transport cheap. In particular, don't start a Python interpreter
# for each curl or import urllib in unrelated Python processes.
CURL = r'''#!/bin/bash
set -eu
read -r header
[[ "$header" == "Authorization: Bearer offline" ]]
method=GET
output=
while (( $# )); do
  case "$1" in
    -X) method=$2; shift ;;
    -o) output=$2; shift ;;
    -w) format=$2; shift ;;
    --data-binary) body=${2#@}; shift ;;
    https://*) url=$1 ;;
  esac
  shift
done
printf '%s %s\n' "$method" "${url%%&before=*}" >> calls
case "$url" in
  */athlete/activities\?*)
    if [[ "$SCENARIO" == history ]]; then
      page=${url#*page=}
      payload="list-${page%%&*}.json"
    else
      payload=list.json
    fi
    ;;
  */streams\?*) payload=streams.json ;;
  */activities/*)
    id=${url##*/}
    if [[ "$method" == PUT ]]; then
      cat "$body" >> "write-$id.json"
    fi
    payload="activity-$id.json" ;;
  *) exit 1 ;;
esac
if [[ -n "$output" ]]; then
  [[ "$format" == '%{http_code}' ]]
  cat "$payload" > "$output"
  printf 200
else
  [[ "$format" == '\n%{http_code}' ]]
  cat "$payload"
  printf '\n200'
fi
'''

WEATHER = '''
import os, sys

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("Unexpected network request during benchmark")

sys.addaudithook(offline)
if sys.argv[0].endswith("strava_sync.py") and os.environ.get("SCENARIO") not in ("cached", "history"):
    import urllib.request

    def fetch(url, timeout):
        with open("calls", "a") as log:
            print("weather", url, file=log)
        return open("weather.json", "rb")

    urllib.request.urlopen = fetch
'''


def prepare(directory, revision, *, reorder_delays=False):
    command = ["git", "ls-tree", "--name-only", revision] if revision else ["git", "ls-files"]
    files = subprocess.check_output(command, cwd=ROOT, text=True)
    for name in files.splitlines():
        if "/" in name or not (name.endswith((".py", ".sh")) or name == "config.default.json"):
            continue
        source = (subprocess.check_output(["git", "show", f"{revision}:{name}"], cwd=ROOT)
                  if revision else (ROOT / name).read_bytes())
        (directory / name).write_bytes(source)
    config = {"strava": {"client_id": "offline", "client_secret": "offline"}}
    if not reorder_delays:
        config["reorder"] = {"request_interval_milliseconds": 0, "write_interval_milliseconds": 0}
    (directory / "config.local.json").write_text(json.dumps(config))
    (directory / ".strava_tokens.json").write_text(json.dumps({
        "access_token": "offline", "refresh_token": "offline", "expires_at": 4102444800}))
    (directory / "curl").write_text(CURL)
    (directory / "curl").chmod(0o700)
    (directory / "sitecustomize.py").write_text(WEATHER)
    (directory / "peaks").mkdir()


def scenario(directory, name):
    if name == "history":
        ids = list(range(10000000000, 10000010000))
        for page, start in enumerate(range(0, len(ids) + 1, HISTORY_PAGE_SIZE), 1):
            rows = [{"id": value} for value in ids[start:start + HISTORY_PAGE_SIZE]]
            (directory / f"list-{page}.json").write_text(json.dumps(rows))
        return ids
    trail = name == "trail"
    ids = list(range(101, 111)) if name in ("batch", "cached", "reorder") else [101]
    duration = 14400 if trail else 1200
    activities = [
        dict(id=value, name="晨跑", description="手写备注", sport_type="TrailRun" if trail else "Run",
             start_date="2020-01-01T00:00:00Z", start_date_local="2020-01-01T08:00:00Z",
             moving_time=duration, start_latlng=[30, 110]) for value in ids]
    for activity in activities:
        if name == "reorder":
            activity["sport_type"] = "TrailRun"
            activity["description"] += ("\n温度: 10°C - 12°C\nPowered By www.gearaut.com"
                                        "\n后记\nhttps://summitbag.com/example")
        (directory / f"activity-{activity['id']}.json").write_text(json.dumps(activity))
    (directory / "list.json").write_text(json.dumps(activities))
    elapsed = list(range(0, duration + 1, 1 if trail else 5))
    streams = {"time": {"data": elapsed}, "altitude": {"data": elapsed},
               "latlng": {"data": [[30 + t / 60000, 110 + t / 60000] for t in elapsed]}}
    (directory / "streams.json").write_text(json.dumps(streams))
    hourly = {"time": [1577836800 + 3600 * i for i in range(5)],
              "temperature_2m": [12] * 5, "apparent_temperature": [10] * 5,
              "wind_speed_10m": [5] * 5, "relative_humidity_2m": [71] * 5, "weather_code": [0] * 5}
    (directory / "weather.json").write_text(json.dumps([{"hourly": hourly}] * (duration // 600 + 1)))
    database = directory / "peaks/RunLogChinaPeaks.sqlite"
    database.unlink(missing_ok=True)
    if trail:
        connection = sqlite3.connect(database)
        with connection:
            connection.execute("CREATE TABLE osm_peak (id, name, elevation_m, lat, lon)")
            connection.executemany("INSERT INTO osm_peak VALUES (?,?,?,?,?)", [
                (i, f"山峰{i}", 100 + i, 30 + i // 10 * .025, 110 + i % 10 * .025)
                for i in range(100)])
        connection.close()
    return ids


def run(directory, name, ids):
    state = directory / ".strava_weather_state.json"
    usage = directory / ".strava_api_usage.json"
    state.unlink(missing_ok=True)
    usage.unlink(missing_ok=True)
    cached = name in ("cached", "history")
    if cached:
        state.write_text(json.dumps({"version": 1, "activities": {str(i): "updated" for i in ids}}))
    (directory / "calls").write_text("")
    for path in directory.glob("write-*.json"):
        path.unlink()
    args = ["--all"] if len(ids) > 1 else ["--activity-id", str(ids[0])]
    environment = {"PATH": f"{directory}:{os.environ['PATH']}", "PYTHONPATH": str(directory), "SCENARIO": name,
                   "TMPDIR": str(directory), "HOME": str(directory)}
    command = ["bash", "update_strava_weather.sh", "sync", *args]
    if name == "history":
        command.extend(["--page-size", str(HISTORY_PAGE_SIZE)])
    if name == "reorder":
        command = ["bash", "reorder_summitbag.sh"]
        environment["YES"] = "1"
    start = time.perf_counter()
    result = subprocess.run(command, cwd=directory,
                            env=environment, capture_output=True, text=True, timeout=180)
    seconds = time.perf_counter() - start
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    writes = {p.name: json.loads(p.read_text()) for p in directory.glob("write-*.json")}
    calls = (directory / "calls").read_text().splitlines()
    requests = json.loads(usage.read_text())["read_daily"]
    expected = 0 if cached else len(ids)
    expected_weather = 0 if name == "reorder" else expected
    pages = len(ids) // HISTORY_PAGE_SIZE + 1 if name == "history" else int(len(ids) > 1)
    expected_requests = (2 if name == "reorder" else 3) * expected + pages
    weather = sum(line.startswith("weather ") for line in calls)
    if len(writes) != expected or weather != expected_weather or requests != expected_requests:
        raise AssertionError(f"{name}: unexpected write or request count")
    saved = json.loads(state.read_text()) if state.exists() else None
    if (saved is None) != (name == "reorder"):
        raise AssertionError(f"{name}: unexpected sync state")
    return seconds, (calls, writes, saved, requests)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="37754f3")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--scenario", choices=SCENARIOS, action="append")
    parser.add_argument("--reorder-delays", action="store_true",
                        help="include configured sleeps in the reorder benchmark")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as temp:
        roots = [Path(temp) / name for name in ("baseline", "current")]
        for root, rev in zip(roots, (args.baseline, None)):
            root.mkdir()
            prepare(root, rev, reorder_delays=args.reorder_delays)
        for name in args.scenario or SCENARIOS:
            for root in roots:
                ids = scenario(root, name)
            samples = [[], []]
            for turn in range(args.repeat):
                outputs = []
                for side in (turn % 2, 1 - turn % 2):
                    seconds, output = run(roots[side], name, ids)
                    samples[side].append(seconds)
                    outputs.append(output)
                if outputs[0] != outputs[1]:
                    raise AssertionError(f"{name}: requests, payloads, state or quota differ")
            old, new = map(statistics.median, samples)
            print(f"{name:8} {old:.4f}s -> {new:.4f}s  {old / new:.2f}x  "
                  f"Strava={output[-1]}  PUT={len(output[1])}", flush=True)


if __name__ == "__main__":
    main()
