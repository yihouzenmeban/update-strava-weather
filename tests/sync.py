#!/usr/bin/env python3
"""Exercise sync with synthetic activities and no external API calls."""

import contextlib
import datetime as dt
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BLOCK = ("温度: 20.00°C - 22.00°C  体感温度: 30.00°C - 32.00°C\n"
         "湿度: 60.00% - 70.00%  风速: 3.00 km/h - 5.00 km/h\nPowered By www.gearaut.com")
MOUNTAINS = "⛰️ 馒头峪 (767 m) • ⛰️ 萝芭地北尖 (1,146 m) | 🌐 summitbag.com"

CURL_MOCK = r'''#!/usr/bin/env python3
import datetime as dt
import json, stat, sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
args = sys.argv[1:]
data = sys.stdin.read().strip()
url = next(arg for arg in args if arg.startswith("https://"))
assert url.startswith(("https://www.strava.com/api/v3/", "https://api-v3.strava.com/"))
method = args[args.index("-X") + 1] if "-X" in args else "GET"
scenario = json.loads(Path("scenario.json").read_text())
log = Path("requests.jsonl")
if url.endswith("/oauth/token"):
    assert parse_qs(data)["grant_type"] == ["refresh_token"]
    with log.open("a") as output:
        output.write(json.dumps({"kind": "refresh"}) + "\n")
    if scenario["refresh_failure"] == "network":
        sys.exit(7)
    print("invalid json\n200", end="")
    sys.exit()
assert data == "Authorization: Bearer test-access-token"
entry = {"kind": "strava", "method": method, "url": url}
status = "200"
parsed = urlsplit(url)
query = parse_qs(parsed.query)
activity_id = parsed.path.split("/activities/")[-1].split("/")[0]
dataset = scenario.get("activities", [scenario["activity"]])
details = {str(item["id"]): item for item in dataset}
details.update(scenario.get("details", {}))
if method == "PUT":
    path = Path(args[args.index("--data-binary") + 1][1:])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    body = json.loads(path.read_text())
    entry["body"] = body
    status = str(scenario.get("put_status_by_id", {}).get(activity_id, scenario.get("put_status", 200)))
    payload = dict(body, id=scenario.get("put_id", int(activity_id)),
                   id_str=str(scenario.get("put_id", int(activity_id))))
elif "/athlete/activities?" in url:
    page = int(query.get("page", [1])[0])
    count = int(query.get("per_page", [1])[0])
    status = str(scenario.get("list_status_by_page", {}).get(str(page), 200))
    if "pages" in scenario:
        payload = scenario["pages"][page - 1] if page <= len(scenario["pages"]) else []
    else:
        after = int(query.get("after", [0])[0])
        before = int(query.get("before", [253402300799])[0])
        dataset = [item for item in dataset if after < dt.datetime.fromisoformat(
            item["start_date"].replace("Z", "+00:00")).timestamp() < before]
        payload = [] if scenario.get("empty") else dataset[(page - 1) * count:page * count]
elif "/streams?" in url:
    payload = scenario.get("streams", {"latlng": {"data": [None, [39.9, 116.4]]}})
    status = str(scenario.get("streams_status", 200))
else:
    payload = details[activity_id]
    status = str(scenario.get("get_status_by_id", {}).get(activity_id, 200))
if scenario.get("expire_after") == ("list" if "/athlete/activities?" in url else "detail"):
    cache = Path(".strava_tokens.json")
    tokens = json.loads(cache.read_text())
    tokens["expires_at"] = 0
    cache.write_text(json.dumps(tokens))
assert args[args.index("-w") + 1] == r"\n%{http_code}"
print(json.dumps(payload))
with log.open("a") as output:
    output.write(json.dumps(entry) + "\n")
print(status, end="")
'''

WEATHER_MOCK = r'''
import json, os, sys
from pathlib import Path
if os.environ.get("COUNT_STARTS") and Path(sys.argv[0]).name != "curl":
    with open("starts", "a") as log:
        print("start", file=log)
import urllib.error, urllib.request
class Response:
    def __init__(self, payload): self.payload = payload
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self): return json.dumps(self.payload).encode()
def urlopen(request, timeout=None):
    from project_config import load_config
    url = request if isinstance(request, str) else request.full_url
    weather = load_config()["weather"]
    if weather.get("proxy_url"):
        assert url.startswith(weather["proxy_url"].rstrip("/") + "/v1/")
        assert request.get_header("Authorization") == "Bearer " + weather["proxy_token"]
        assert request.get_header("User-agent").startswith("update-strava-weather/")
        assert weather["proxy_token"] not in url
    else:
        assert url.startswith(("https://api.open-meteo.com/", "https://archive-api.open-meteo.com/")), url
        assert isinstance(request, str) or not request.has_header("Authorization")
    with open("requests.jsonl", "a") as log:
        log.write(json.dumps({"kind": "weather", "url": url}) + "\n")
    scenario = json.loads(Path("scenario.json").read_text())
    if "weather_429" in scenario:
        import time
        def fail_sleep(delay):
            raise AssertionError(f"unexpected sleep: {delay}")
        time.sleep = fail_sleep
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", scenario["weather_429"], None)
    if scenario.get("weather_error"):
        raise urllib.error.URLError("synthetic network failure")
    return Response(scenario["weather"])
urllib.request.urlopen = urlopen
'''


class SyncFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="strava-sync-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        for name in ("update_strava_weather.sh", "strava_oauth.py", "strava_sync.py", "weather_template.py",
                     "project_config.py", "config.default.json", "peaks.py", "api_usage.py", "activity_update.py",
                     "title_sync.py", "strava_api.py"):
            if (ROOT / name).exists():
                shutil.copy2(ROOT / name, self.directory)
        self.config = {"strava": {"client_id": "test-client-id", "client_secret": "test-client-secret"},
                       "commute": {"enabled": True}}
        (self.directory / "config.local.json").write_text(json.dumps(self.config))
        (self.directory / ".strava_tokens.json").write_text(json.dumps({
            "access_token": "test-access-token", "refresh_token": "test-refresh-token", "expires_at": 4102444800,
        }))
        self.runtime = self.directory / "runtime"
        self.runtime.mkdir()
        (self.directory / "bin").mkdir()
        curl = self.directory / "bin/curl"
        curl.write_text(CURL_MOCK)
        curl.chmod(0o755)
        (self.directory / "sitecustomize.py").write_text(WEATHER_MOCK)
        self.environment = os.environ.copy()
        for name in ("ACTIVITY_ID", "YES", "DRY_RUN", "FORCE", "WEATHER_DESC", "WEATHER_DESC_FILE",
                     "WEATHER_EMOJI", "WEATHER_EMOJI_FILE", "WEATHER_TEMPLATE_FILE", "REORDER_SUMMITBAG", "MAP_STYLE",
                     "STRAVA_COMMUTE_FIX", "STRAVA_VISIBILITY_FIX",
                     "STRAVA_SYNC_ACTIVITY_FILE", "STRAVA_REORDER_ONLY", "CLIENT_ID", "CLIENT_SECRET"):
            self.environment.pop(name, None)
        self.environment.update(PATH=f'{self.directory / "bin"}:{os.environ["PATH"]}',
                                PYTHONPATH=str(self.directory), TMPDIR=str(self.runtime))
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).replace(hour=7, minute=5, second=0, microsecond=0)
        self.activity = {"id": 123, "name": "晨跑", "description": "原备注",
                         "start_date": start.isoformat(), "start_date_local": start.replace(tzinfo=None).isoformat() + "Z",
                         "moving_time": 1200, "start_latlng": [39.9, 116.4], "trainer": False, "sport_type": "Run"}
        sample = start.replace(minute=0).timestamp()
        self.scenario = {"activity": self.activity,
                         "weather": {"minutely_15": {
                             "time": [sample, sample + 900, sample + 1800],
                             "temperature_2m": [20, 26, 20], "apparent_temperature": [30, 36, 30],
                             "relative_humidity_2m": [60, 90, 60], "wind_speed_10m": [3, 9, 3],
                             "weather_code": [0, 61, 0], "cloud_cover": [0, 100, 0], "precipitation": [0, 1, 0],
                         }}}
        self.state = self.directory / ".strava_weather_state.json"

    def sync(self, *args, **environment):
        (self.directory / "scenario.json").write_text(json.dumps(self.scenario))
        return subprocess.run(["bash", "update_strava_weather.sh", "sync", *args], cwd=self.directory,
                              env=dict(self.environment, **environment), input="", text=True,
                              capture_output=True, timeout=30)

    def requests(self):
        path = self.directory / "requests.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def clear_requests(self):
        (self.directory / "requests.jsonl").unlink(missing_ok=True)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def enable_override_gearaut(self):
        (self.directory / "config.local.json").write_text(json.dumps(
            dict(self.config, weather={"override_gearaut": True})))


class SyncTests(SyncFixture):
    def test_help_works_before_login(self):
        (self.directory / "config.local.json").unlink()
        result = self.sync("--help")
        self.assert_success(result)
        self.assertIn("--activity-id", result.stdout)
        self.assertEqual(self.requests(), [])

    def test_batch_reuses_python_processes_across_activities(self):
        starts = self.directory / "starts"
        counts = []
        for size in (1, 2):
            starts.write_text("")
            self.clear_requests()
            self.scenario["activities"] = [dict(self.activity, id=123 + i) for i in range(size)]
            self.assert_success(self.sync("--all", "--force", COUNT_STARTS="1"))
            self.assertEqual(sum(item.get("method") == "PUT" for item in self.requests()), size)
            counts.append(len(starts.read_text().splitlines()))
        self.assertGreater(counts[0], 0)
        self.assertEqual(counts[0], counts[1])

    def test_peak_matching_and_weather_share_one_track_request(self):
        self.activity["start_latlng"] = []
        self.scenario["streams"] = {"latlng": {"data": [None, [39.9, 116.4], [39.91, 116.41]]}}
        self.assert_success(self.sync("--activity-id", "123"))
        streams = [entry for entry in self.requests() if "/streams?" in entry["url"]]
        self.assertEqual(len(streams), 1)
        self.assertEqual(self.requests()[-1]["method"], "PUT")

    def test_configured_new_base_url_is_used_for_all_requests(self):
        (self.directory / "config.local.json").write_text(json.dumps({
            "strava": {**self.config["strava"], "api_base_url": "https://api-v3.strava.com"}}))
        self.assert_success(self.sync("--activity-id", "123"))
        urls = [entry["url"] for entry in self.requests() if "strava.com" in entry["url"]]
        self.assertTrue(urls)
        self.assertTrue(all(url.startswith("https://api-v3.strava.com/") for url in urls), urls)

    def test_weather_proxy_handles_forecast_and_archive_with_private_auth(self):
        origin = "https://weather.example.workers.dev"
        self.config["weather"] = {"proxy_url": origin + "/", "proxy_token": "synthetic-value"}
        (self.directory / "config.local.json").write_text(json.dumps(self.config))
        series = self.scenario["weather"]["minutely_15"]
        self.scenario["streams"] = {"latlng": {"data": [[39.9, 116.4], [40, 117]]},
                                    "time": {"data": [0, 600]}, "altitude": {"data": [50, 120]}}
        for days, path, field in ((1, "forecast", "minutely_15"), (10, "archive", "hourly")):
            with self.subTest(path=path):
                self.clear_requests()
                start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
                self.activity["start_date"] = start.isoformat()
                series["time"] = [start.timestamp() + t for t in (0, 300, 600)]
                self.scenario["weather"] = [{field: series}] * 2
                result = self.sync("--activity-id", "123", "--force", "--dry-run")
                self.assert_success(result)
                self.assertNotIn("synthetic-value", result.stdout + result.stderr)
                urls = [entry["url"] for entry in self.requests() if entry["kind"] == "weather"]
                self.assertEqual(len(urls), 1)
                self.assertEqual(urls[0].split("?")[0], f"{origin}/v1/{path}")
                query = parse_qs(urlsplit(urls[0]).query)
                self.assertIn(field, query)
                self.assertEqual(query["elevation"], ["50,120"])
                self.assertFalse(self.state.exists())

    def test_weather_quota_pause_keeps_queue_and_force_until_retry(self):
        self.scenario["weather_429"] = {"Retry-After": "1800", "X-RateLimit-Window": "3600"}
        self.scenario["activities"] = [self.activity, dict(self.activity, id=124)]
        result = self.sync("--all", "--force")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Open-Meteo HTTP 429，retry_at=", result.stderr)
        self.assertIn("3600", result.stdout)
        self.assertEqual(sum(r["kind"] == "weather" for r in self.requests()), 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["pending"], {"123": True, "124": True})
        self.assertEqual(state["activities"], {})
        self.assertGreater(state["weather_retry"]["until"], dt.datetime.now().timestamp() + 1700)
        self.scenario.pop("weather_429")
        self.clear_requests()
        result = self.sync("--activity-id", "123")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(any(r["kind"] == "weather" for r in self.requests()))
        state["weather_retry"]["until"] = 1
        self.state.write_text(json.dumps(state))
        self.assert_success(self.sync())
        self.assertEqual(json.loads(self.state.read_text())["pending"], {})
        self.assertEqual(sum(r.get("method") == "PUT" for r in self.requests()), 2)

    def test_weather_pause_respects_preview_existing_weather_and_switch_to_worker(self):
        self.scenario["weather_429"] = {"Retry-After": "1800"}
        self.assertEqual(self.sync("--activity-id", "123", "--dry-run").returncode, 1)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.sync("--activity-id", "123").returncode, 1)
        self.scenario.pop("weather_429")
        self.scenario["details"] = {"124": dict(self.activity, id=124, description=BLOCK)}
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "124"))
        self.assertFalse(any(r["kind"] == "weather" for r in self.requests()))
        self.config["weather"] = {"proxy_url": "https://weather.example.org", "proxy_token": "synthetic-value"}
        (self.directory / "config.local.json").write_text(json.dumps(self.config))
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertEqual(sum(r["kind"] == "weather" for r in self.requests()), 1)
        self.assertEqual(json.loads(self.state.read_text())["pending"], {})

    def test_activity_id_str_is_accepted_when_present(self):
        self.activity["id_str"] = "123"
        self.assert_success(self.sync("--activity-id", "123"))

    def test_activity_id_str_mismatch_is_rejected(self):
        self.activity["id_str"] = "999"
        result = self.sync("--activity-id", "123")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("不一致", result.stderr + result.stdout)

    def test_failed_shared_track_is_not_requested_twice(self):
        self.activity["start_latlng"] = []
        self.scenario["streams_status"] = 500
        result = self.sync("--activity-id", "123")
        self.assertNotEqual(result.returncode, 0)
        streams = [entry for entry in self.requests() if "/streams?" in entry["url"]]
        self.assertEqual(len(streams), 1)
        self.assertFalse(any(entry.get("method") == "PUT" for entry in self.requests()))
        self.assertEqual(json.loads(self.state.read_text())["pending"], {"123": False})

    def test_budget_pause_before_scan_makes_no_requests(self):
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        (self.directory / ".strava_api_usage.json").write_text(json.dumps({
            "daily_date": today, "read_daily": 1800, "window": [],
        }))
        result = self.sync("--all")
        self.assertEqual(result.returncode, 4, result.stderr + result.stdout)
        self.assertEqual(self.requests(), [])
        self.assertIn("预留", result.stderr)

    def test_budget_pause_during_scan_keeps_discovered_queue(self):
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        (self.directory / ".strava_api_usage.json").write_text(json.dumps({
            "daily_date": today, "read_daily": 1799, "window": [],
        }))
        result = self.sync("--page-size", "1")
        self.assertEqual(result.returncode, 4, result.stderr + result.stdout)
        self.assertEqual(len(self.requests()), 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["pending"], {"123": False})
        self.assertIsNone(state["last_scan"])
        self.assertIsNotNone(state["scan_from"])

    def test_budget_pause_between_activities_keeps_remaining_queue(self):
        (self.directory / "config.local.json").write_text(json.dumps(dict(
            self.config, rate_limit={"read_daily": 10, "reserve_read_daily": 6})))
        self.scenario["activities"] = [self.activity, dict(self.activity, id=124)]
        result = self.sync()
        self.assertEqual(result.returncode, 4, result.stderr + result.stdout)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["activities"], {"123": "updated"})
        self.assertEqual(state["pending"], {"124": False})
        self.assertFalse(any("/activities/124" in item["url"] for item in self.requests()))

    def test_custom_title_is_used_in_preview_updates_and_repeated_force(self):
        path = self.directory / "config.local.json"
        path.write_text(json.dumps(dict(self.config, title={"template": "{emoji} | {title} · 跑步"})))
        self.assert_success(self.sync("--activity-id", "123", "--dry-run"))
        self.assertFalse(any(item.get("method") == "PUT" for item in self.requests()))
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "123"))
        body = self.requests()[-1]["body"]
        self.assertEqual(body["name"], "🌧️🥵 | 晨跑 · 跑步")
        self.scenario["activity"].update(body)
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        self.assertFalse(any(item.get("method") == "PUT" for item in self.requests()))

    def test_title_can_be_disabled_without_affecting_weather(self):
        (self.directory / "config.local.json").write_text(json.dumps(dict(self.config, title={"enabled": False})))
        self.activity["name"] = "晨跑 🏔️"
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertEqual(set(self.requests()[-1]["body"]), {"description", "selected_polyline_style"})

    def test_map_style_prefers_power_and_falls_back_to_pace(self):
        # 默认活动是 Run 且无功率数据：用配速图
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertEqual(self.requests()[-1]["body"]["selected_polyline_style"], "pace")
        # 有功率数据（average_watts）：改用功率图
        self.activity["average_watts"] = 180.5
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        self.assertEqual(self.requests()[-1]["body"]["selected_polyline_style"], "power")
        # 骑行无功率数据同样回退配速图
        self.activity["sport_type"] = "Ride"
        del self.activity["average_watts"]
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        self.assertEqual(self.requests()[-1]["body"]["selected_polyline_style"], "pace")

    def test_map_style_absent_for_walk(self):
        # 步行不设地图样式（即使有功率数据也不动）
        self.activity["sport_type"] = "Walk"
        self.activity["average_watts"] = 200.0
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertNotIn("selected_polyline_style", self.requests()[-1]["body"])

    def test_map_style_absent_for_trail_run_hike_and_when_disabled(self):
        # 越野跑即使有功率数据也不动地图样式
        self.activity["sport_type"] = "TrailRun"
        self.activity["average_watts"] = 200.0
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertNotIn("selected_polyline_style", self.requests()[-1]["body"])
        # 徒步同越野跑一样不动地图样式
        self.activity["sport_type"] = "Hike"
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        self.assertNotIn("selected_polyline_style", self.requests()[-1]["body"])
        # 配置关闭后普通跑步也不设置
        (self.directory / "config.local.json").write_text(json.dumps(dict(self.config, map_style={"enabled": False})))
        self.activity["sport_type"] = "Run"
        self.clear_requests()
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        self.assertNotIn("selected_polyline_style", self.requests()[-1]["body"])

    def test_gearaut_weather_with_power_gets_power_style_only(self):
        # gearaut 天气在场时不查天气、不动描述；有功率数据只下发功率样式
        self.scenario["activity"] = dict(self.activity, description=BLOCK, average_watts=210.0)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "power"})
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))
        self.assertEqual(json.loads(self.state.read_text())["activities"], {"123": "updated"})

    def test_gearaut_weather_trail_run_recomputed_with_trail_algorithm(self):
        # 打开越野多点开关后不再跳过 gearaut：用轨迹多点算法重算并替换天气块，备注保留
        self.enable_override_gearaut()
        self.activity.update(sport_type="TrailRun", moving_time=7200, name="老君山 🌞",
                             description="原备注\n" + BLOCK)
        self.scenario["activity"] = self.activity
        self.scenario["streams"] = {
            "latlng": {"data": [[39.90, 116.40], [39.93, 116.43], [39.95, 116.45],
                                [39.98, 116.48], [40.00, 116.50]]},
            "altitude": {"data": [1000, 1500, 2200, 1500, 1100]},
            "time": {"data": [0, 1800, 3600, 5400, 7200]},
        }
        start = dt.datetime.fromisoformat(
            self.activity["start_date"].replace("Z", "+00:00")).timestamp()

        def series(temp, apparent, wind, code):
            times = [start + offset for offset in (-900, 0, 3600, 7200, 8100)]
            return {"minutely_15": {"time": times, "temperature_2m": [temp] * 5,
                                    "apparent_temperature": [apparent] * 5,
                                    "relative_humidity_2m": [60] * 5,
                                    "wind_speed_10m": [wind] * 5, "weather_code": [code] * 5}}

        # 每 10 分钟一个目标时刻，轨迹点稀疏时最近点去重后为全部 5 个点
        self.scenario["weather"] = [series(10, 8, 5, 0), series(5, 2, 10, 0),
                                    series(-5, -12, 35, 71), series(5, 2, 10, 0),
                                    series(12, 10, 6, 0)]
        self.assert_success(self.sync("--activity-id", "123"))
        requests = self.requests()
        streams = [entry for entry in requests if "/streams?" in entry["url"]]
        self.assertEqual(len(streams), 1)
        self.assertEqual(parse_qs(urlsplit(streams[0]["url"]).query)["keys"],
                         ["latlng,altitude,time"])
        self.assertTrue(any(entry["kind"] == "weather" for entry in requests))
        puts = [entry for entry in requests if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        body = puts[0]["body"]
        self.assertIn("原备注", body["description"])
        self.assertIn("Not Powered By www.gearaut.com", body["description"])
        self.assertEqual(body["description"].count("www.gearaut.com"), 1)
        self.assertIn("-5.00°C - 12.00°C", body["description"])
        self.assertIn("❄️", body["name"])
        self.assertEqual(json.loads(self.state.read_text())["activities"], {"123": "updated"})

    def test_trail_run_without_track_overwrites_gearaut_with_single_point(self):
        # 打开开关后越野跑没轨迹时退回起点单点，但仍覆盖 gearaut 天气
        self.enable_override_gearaut()
        self.activity.update(sport_type="TrailRun", description="原备注\n" + BLOCK)
        self.scenario["activity"] = self.activity
        self.scenario["streams"] = {"latlng": {"data": []}}
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertIn("原备注", puts[0]["body"]["description"])
        self.assertIn("Not Powered By www.gearaut.com", puts[0]["body"]["description"])

    def test_gearaut_weather_hike_still_skipped(self):
        # 只有越野跑改规则：徒步有 gearaut 天气时仍跳过，不查天气
        self.scenario["activity"] = dict(self.activity, sport_type="Hike", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))
        self.assertFalse(any(entry.get("method") == "PUT" for entry in self.requests()))

    def test_long_ride_overrides_gearaut_when_override_enabled(self):
        # 个人覆盖范围：越野跑 + 大于 20km 的骑行；恰好 20km 不覆盖
        self.enable_override_gearaut()
        self.activity.update(sport_type="Ride", distance=20001.0, moving_time=3600,
                             description="原备注\n" + BLOCK)
        self.scenario["activity"] = self.activity
        self.scenario["streams"] = {
            "latlng": {"data": [[39.90, 116.40], [39.95, 116.45], [40.00, 116.50]]},
            "altitude": {"data": [50, 300, 60]},
            "time": {"data": [0, 1800, 3600]},
        }
        start = dt.datetime.fromisoformat(
            self.activity["start_date"].replace("Z", "+00:00")).timestamp()
        def series(temp):
            times = [start + offset for offset in (-900, 0, 1800, 3600, 4500)]
            return {"minutely_15": {"time": times, "temperature_2m": [temp] * 5,
                                    "apparent_temperature": [temp] * 5,
                                    "relative_humidity_2m": [60] * 5,
                                    "wind_speed_10m": [5] * 5, "weather_code": [0] * 5}}
        self.scenario["weather"] = [series(10), series(5), series(12)]
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertIn("Not Powered By www.gearaut.com", puts[0]["body"]["description"])
        self.assertIn("5.00°C - 12.00°C", puts[0]["body"]["description"])
        # 恰好 20km：gearaut 天气保留，不查天气
        self.clear_requests()
        self.activity["distance"] = 20000.0
        self.scenario["activity"] = self.activity
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        # force 会重算，但不覆盖判定只看距离：天气请求仍发出（force 本身要求重算）
        self.assertTrue(any(entry["kind"] == "weather" for entry in self.requests()))

    def test_ride_at_20km_keeps_gearaut_weather(self):
        self.enable_override_gearaut()
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=20000.0,
                                         description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))

    def test_run_fallback_uses_track_multipoint_by_default(self):
        # 所有运动兜底统一：路跑 gearaut 没写时也沿轨迹每 10 分钟采样
        self.activity.update(sport_type="Run", moving_time=3600, description="原备注")
        self.scenario["activity"] = self.activity
        self.scenario["streams"] = {
            "latlng": {"data": [[39.90, 116.40], [39.95, 116.45], [40.00, 116.50]]},
            "altitude": {"data": [50, 300, 60]},
            "time": {"data": [0, 1800, 3600]},
        }
        start = dt.datetime.fromisoformat(
            self.activity["start_date"].replace("Z", "+00:00")).timestamp()
        def series(temp):
            times = [start + offset for offset in (-900, 0, 1800, 3600, 4500)]
            return {"minutely_15": {"time": times, "temperature_2m": [temp] * 5,
                                    "apparent_temperature": [temp] * 5,
                                    "relative_humidity_2m": [60] * 5,
                                    "wind_speed_10m": [5] * 5, "weather_code": [0] * 5}}
        self.scenario["weather"] = [series(10), series(5), series(12)]
        self.assert_success(self.sync("--activity-id", "123"))
        weather = [entry for entry in self.requests() if entry["kind"] == "weather"]
        self.assertEqual(len(weather), 1)
        self.assertIn("latitude=39.9%2C39.95%2C40.0", weather[0]["url"])
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertIn("5.00°C - 12.00°C", puts[0]["body"]["description"])

    def test_gearaut_weather_trail_run_skipped_by_default(self):
        # 默认关开关：越野跑和其它活动一样，gearaut 写了就跳过，轨迹只拉坐标
        self.scenario["activity"] = dict(self.activity, sport_type="TrailRun", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        requests = self.requests()
        self.assertFalse(any(entry["kind"] == "weather" for entry in requests))
        self.assertFalse(any(entry.get("method") == "PUT" for entry in requests))
        streams = [entry for entry in requests if "/streams?" in entry["url"]]
        self.assertEqual(len(streams), 1)
        self.assertEqual(parse_qs(urlsplit(streams[0]["url"]).query)["keys"], ["latlng"])

    def test_trail_run_force_uses_multipoint_by_default(self):
        # 兜底多点默认开：force 重算走轨迹采样（无时间流时退回单点）
        self.scenario["activity"] = dict(self.activity, sport_type="TrailRun",
                                         description="原备注\n" + BLOCK)
        self.assert_success(self.sync("--activity-id", "123", "--force"))
        requests = self.requests()
        streams = [entry for entry in requests if "/streams?" in entry["url"]]
        self.assertEqual(len(streams), 1)
        self.assertEqual(parse_qs(urlsplit(streams[0]["url"]).query)["keys"],
                         ["latlng,altitude,time"])
        weather = [entry for entry in requests if entry["kind"] == "weather"]
        self.assertEqual(len(weather), 1)
        self.assertNotIn("latitude=39.9%2C", weather[0]["url"])
        puts = [entry for entry in requests if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertIn("Not Powered By www.gearaut.com", puts[0]["body"]["description"])

    def test_commute_fix_disabled_by_default(self):
        # 通勤修正是个人偏好，仓库默认关：短骑行不标通勤、不改可见性
        (self.directory / "config.local.json").write_text(json.dumps(
            {"strava": self.config["strava"]}))
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=8000.0,
                                          commute=False, description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        for put in puts:
            self.assertNotIn("commute", put["body"])
            self.assertNotIn("visibility", put["body"])

    def test_short_ride_commute_fix_shares_one_put(self):
        # ≤10km 非通勤骑行：通勤+静音+可见性「只有你」与地图样式同一次 PUT
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=8000.0,
                                          commute=False, description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace",
                                           "commute": True, "hide_from_home": True,
                                           "visibility": "only_me"})

    def test_short_ride_without_weather_gets_everything_in_one_put(self):
        # 无天气的短骑行：天气块、样式、通勤、静音、可见性仍只发一次 PUT
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=8000.0,
                                          commute=False)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        body = puts[0]["body"]
        self.assertIn("温度:", body["description"])
        self.assertEqual(body["selected_polyline_style"], "pace")
        self.assertEqual(body["commute"], True)
        self.assertEqual(body["hide_from_home"], True)
        self.assertEqual(body["visibility"], "only_me")

    def test_long_ride_is_not_commute_fixed(self):
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=15000.0,
                                          commute=False, description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace"})
        self.assertNotIn("visibility", puts[0]["body"])

    def test_already_commute_short_ride_gets_visibility_in_put(self):
        # 到站时 commute 已是 True 的短骑行：不重复改通勤，但可见性不是「只有你」时
        # visibility=only_me 随同一次 PUT 提交
        # （2026-11-10 活动 20920035302：旧条件只看 commute_fix，静默漏记）
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=5000.0,
                                          commute=True, visibility="everyone", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace", "visibility": "only_me"})

    def test_already_only_me_short_ride_keeps_visibility_out_of_put(self):
        # 短骑行已是「只有你」：PUT 不带 visibility
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=5000.0,
                                          commute=True, visibility="only_me", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace"})

    def test_long_commute_ride_gets_visibility_in_put(self):
        # 超 10km 的通勤骑行：距离超线也不漏改，visibility=only_me 随 PUT 提交
        # （2026-12-02 活动 21202704503：10.033km 通勤骑行，旧的 ≤10km 条件漏记）
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=15000.0,
                                          commute=True, visibility="everyone", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace", "visibility": "only_me"})

    def test_long_non_commute_ride_gets_no_visibility(self):
        # 超 10km 的非通勤骑行：不是通勤就不改可见性
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=15000.0,
                                          commute=False, visibility="everyone", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace"})

    def test_existing_short_ride_gets_visibility_only_put(self):
        # 天气已处理、无其它待改项的短骑行：可见性是唯一变化时 PUT 照发，
        # 只提交 visibility=only_me（不被提前返回跳过）
        (self.directory / "config.local.json").write_text(json.dumps(dict(self.config, map_style={"enabled": False})))
        self.scenario["activity"] = dict(self.activity, sport_type="Ride", distance=5000.0,
                                          commute=True, visibility="everyone", description=BLOCK)
        self.assert_success(self.sync("--activity-id", "123"))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"visibility": "only_me"})
        self.assertEqual(json.loads(self.state.read_text())["activities"], {"123": "updated"})

    def test_invalid_title_fails_before_any_requests_or_state_updates(self):
        (self.directory / "config.local.json").write_text(json.dumps(dict(self.config, title={"template": "{wrong}"})))
        result = self.sync("--activity-id", "123")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("标题模板", result.stderr)
        self.assertEqual(self.requests(), [])
        self.assertFalse(self.state.exists())

    def test_inline_template_and_scan_defaults_come_from_shared_config(self):
        (self.directory / "config.local.json").write_text(json.dumps(dict(self.config,
            weather={"template": "天气 {t_min:.1f}～{t_max:.1f}°C"}, sync={"page_size": 17, "lookback_days": 2})))
        self.assert_success(self.sync())
        self.assertEqual(self.requests()[-1]["body"]["description"], "原备注\n天气 22.0～26.0°C")
        query = parse_qs(urlsplit(self.requests()[0]["url"]).query)
        self.assertEqual(query["per_page"], ["17"])
        self.assertAlmostEqual(int(query["before"][0]) - int(query["after"][0]), 2 * 86400, delta=2)

    def test_without_custom_file_environment_credentials_use_default_behavior(self):
        (self.directory / "config.local.json").unlink()
        self.assert_success(self.sync("--activity-id", "123", CLIENT_ID="test-client-id", CLIENT_SECRET="test-client-secret"))
        self.assertIn("Not Powered By www.gearaut.com 🍚", self.requests()[-1]["body"]["description"])

    def test_missing_weather_is_written_once_and_cached_with_private_permissions(self):
        self.activity["description"] += "\nhttps://summitbag.com/example"
        self.assert_success(self.sync())
        requests = self.requests()
        self.assertEqual(len(requests), 5)  # list, detail, streams(山峰匹配), weather, PUT
        body = requests[-1]["body"]
        self.assertEqual(body["name"], "晨跑 🌧️🥵")
        # 旧 summitbag 行被清除，不再保留
        self.assertNotIn("https://summitbag.com/example", body["description"])
        self.assertIn("温度: 22.00°C - 26.00°C", body["description"])
        self.assertIn("体感温度: 32.00°C - 36.00°C", body["description"])
        self.assertIn("湿度: 70.00% - 90.00%", body["description"])
        self.assertIn("风速: 5.00 km/h - 9.00 km/h", body["description"])
        self.assertTrue(body["description"].endswith("Not Powered By www.gearaut.com 🍚"))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(list(self.runtime.iterdir()), [])
        self.clear_requests()
        self.assert_success(self.sync())
        # 已缓存活动不再为重排重新入队，只查列表
        self.assertEqual(len(self.requests()), 1)
        self.assertIn("/athlete/activities?", self.requests()[0]["url"])
        self.assertFalse(any(entry["kind"] == "weather" or entry.get("method") == "PUT" for entry in self.requests()))

    def test_today_activity_uses_forecast_and_provider_apparent_temperature(self):
        start = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
        self.activity.update(start_date=start.isoformat(), start_date_local=start.replace(tzinfo=None).isoformat() + "Z",
                             moving_time=0)
        sample = start.timestamp()
        self.scenario["weather"]["minutely_15"]["time"] = [sample, sample + 900, sample + 1800]
        self.assert_success(self.sync("--activity-id", "123"))
        weather = next(entry for entry in self.requests() if entry["kind"] == "weather")
        parsed = urlsplit(weather["url"])
        self.assertEqual(parsed.netloc, "api.open-meteo.com")
        self.assertIn("apparent_temperature", parse_qs(parsed.query)["minutely_15"][0].split(","))
        description = self.requests()[-1]["body"]["description"]
        self.assertIn("温度: 20.00°C - 20.00°C  体感温度: 30.00°C - 30.00°C", description)
        self.assertTrue(description.endswith("Not Powered By www.gearaut.com 🍚"))

    def test_own_weather_signature_skips_weather_but_still_applies_map_style(self):
        # 已有我方天气时不查天气，但地图样式仍按流水线在一次 PUT 里下发
        self.scenario["activity"]["description"] = BLOCK.replace(
            "Powered By www.gearaut.com", "Not Powered By www.gearaut.com 🍚")
        self.assert_success(self.sync())
        self.assertEqual(json.loads(self.state.read_text())["activities"], {"123": "updated"})
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace"})

    def test_existing_weather_and_indoor_activities_are_remembered(self):
        for indoor in (False, True):
            with self.subTest(indoor=indoor):
                self.state.unlink(missing_ok=True)
                self.clear_requests()
                self.scenario["activity"] = dict(self.activity, trainer=indoor, description="原备注\n" + BLOCK)
                self.assert_success(self.sync())
                if indoor:
                    self.assertTrue(all(entry.get("method") == "GET" for entry in self.requests()))
                else:
                    # 有天气只跳过天气步；地图样式仍在一次 PUT 里下发
                    puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
                    self.assertEqual([put["body"] for put in puts], [{"selected_polyline_style": "pace"}])
                self.clear_requests()
                self.assert_success(self.sync())
                # 已缓存活动不再为重排/山峰更新重新入队，只查列表
                self.assertEqual(len(self.requests()), 1)

    def test_dry_run_never_writes_remote_activity_or_processed_state(self):
        for arguments, environment in ((("--dry-run",), {}), ((), {"DRY_RUN": "1", "YES": "1"})):
            with self.subTest(arguments=arguments):
                self.clear_requests()
                self.assert_success(self.sync(*arguments, **environment))
                self.assertTrue(all(entry.get("method") != "PUT" for entry in self.requests()))
                self.assertFalse(self.state.exists())

    def test_force_recalculates_cached_activity_and_existing_weather(self):
        for signature in ("Not Powered By www.gearaut.com 🍚", "Not Powered By www.gearaut.com 👻",
                          "Powered By www.gearaut.com"):
            with self.subTest(signature=signature):
                block = BLOCK.replace("Powered By www.gearaut.com", signature)
                self.scenario["activity"] = dict(self.activity, description="原备注\n" + block)
                self.assert_success(self.sync())
                self.clear_requests()
                self.assert_success(self.sync("--force"))
                self.assertEqual(self.requests()[-1]["method"], "PUT")
                description = self.requests()[-1]["body"]["description"]
                self.assertEqual(description.count("温度:"), 2)
                self.assertEqual(description.count("Not Powered By"), 1)
                self.assertTrue(description.startswith("原备注\n温度: 22.00°C"))
                self.assertTrue(description.endswith("Not Powered By www.gearaut.com 🍚"))

    def test_failures_are_not_cached_and_can_be_retried(self):
        for failure in ({"weather_error": True}, {"put_status": 500}, {"put_id": 999}):
            with self.subTest(failure=failure):
                self.state.unlink(missing_ok=True)
                self.scenario.update(failure)
                self.assertNotEqual(self.sync().returncode, 0)
                state = json.loads(self.state.read_text())
                self.assertNotIn("123", state["activities"])
                self.assertIn("123", state["pending"])
                for key in failure:
                    self.scenario.pop(key)
        self.assert_success(self.sync())
        self.assertTrue(self.state.exists())

    def test_invalid_activity_title_keeps_retry_and_continues_batch(self):
        self.scenario["activities"] = [dict(self.activity, name=42), dict(self.activity, id=124)]
        result = self.sync("--all")
        self.assertEqual(result.returncode, 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["pending"], {"123": False})
        self.assertEqual(state["activities"], {"124": "updated"})
        self.assertNotIn("Traceback", result.stderr)

    def test_404_activity_is_cleared_from_pending_queue(self):
        # 活动已删除（详情 404）：记为 gone 并从待处理队列移出，同步仍算成功；
        # 否则每轮 sync 的列表扫描都会把它重新入队，反复白耗配额
        self.scenario["get_status_by_id"] = {"123": 404}
        self.assert_success(self.sync())
        state = json.loads(self.state.read_text())
        self.assertNotIn("123", state["pending"])
        self.assertEqual(state["activities"].get("123"), "gone")
        # 第二轮列表扫描不再把它入队，不再请求这条活动
        before = len(self.requests())
        self.assert_success(self.sync())
        self.assertFalse(any("activities/123" in entry["url"] for entry in self.requests()[before:]))

    def test_empty_activity_list_advances_scan_without_completed_records(self):
        self.scenario["empty"] = True
        self.assert_success(self.sync())
        self.assertEqual(len(self.requests()), 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["activities"], {})
        self.assertEqual(state["pending"], {})
        self.assertIsInstance(state["last_scan"], int)

    def test_coordinates_use_stream_fallback_and_allow_explicit_location(self):
        self.scenario["activity"] = dict(self.activity, start_latlng=[])
        self.assert_success(self.sync())
        self.assertTrue(any("/streams?" in entry["url"] for entry in self.requests()))
        self.state.unlink()
        self.clear_requests()
        self.scenario["streams_status"] = 404
        self.assertNotEqual(self.sync().returncode, 0)
        self.assertIn("123", json.loads(self.state.read_text())["pending"])
        self.clear_requests()
        self.scenario.pop("streams_status", None)
        # 参与山峰匹配的类型（Run、Ride 等）都会拉轨迹 streams 做匹配；
        # 用不参与的 EBikeRide 隔离验证"显式坐标让天气不再需要轨迹回退"
        self.scenario["activity"] = dict(self.activity, sport_type="EBikeRide")
        self.assert_success(self.sync("--activity-id", "123", "--latitude", "39.9", "--longitude", "116.4"))
        self.assertFalse(any("/streams?" in entry["url"] for entry in self.requests()))
    def test_single_activity_uses_one_detail_read_and_keeps_handwritten_prefix(self):
        prefix = "⛰️ 今天的手写游记\n\n第一段\n第二段\n"
        self.scenario["activity"] = dict(self.activity, description=prefix + MOUNTAINS)
        self.assert_success(self.sync("--activity-id", "123"))
        requests = self.requests()
        # 详情 GET + 山峰匹配的轨迹 streams GET + 写回 PUT
        self.assertEqual([entry["method"] for entry in requests if entry["kind"] == "strava"], ["GET", "GET", "PUT"])
        # summitbag 格式的旧峰行被清掉，手写前缀保留
        self.assertTrue(requests[-1]["body"]["description"].startswith(prefix + "温度:"))
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_cached_activities_are_not_requeued_for_peak_updates(self):
        # 已缓存活动不再为山峰更新重新入队，直接跳过
        self.write_state(activities={"123": "updated"})
        description = BLOCK + "\n" + MOUNTAINS
        self.scenario["activity"] = dict(self.activity, description=description)
        self.assert_success(self.sync())
        # 无 PUT：缓存活动跳过，不重排山峰
        self.assertFalse(any(entry.get("method") == "PUT" for entry in self.requests()))
        self.clear_requests()
        self.assert_success(self.sync())
        self.assertFalse(any(entry["kind"] == "weather" or entry.get("method") == "PUT" for entry in self.requests()))

    def test_disabled_reorder_keeps_cached_activity_fast_skip(self):
        self.write_state(activities={"123": "updated"})
        self.scenario["activity"] = dict(self.activity, description=BLOCK + "\n" + MOUNTAINS)
        self.assert_success(self.sync("--no-reorder-summitbag"))
        self.assertEqual(len(self.requests()), 1)

    def test_computed_weather_updates_only_description_if_title_is_already_correct(self):
        self.scenario["activity"] = dict(self.activity, name="晨跑 🌧️🥵")
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertEqual(set(self.requests()[-1]["body"]), {"description", "selected_polyline_style"})
        # 详情 GET + 山峰匹配的轨迹 streams GET
        self.assertEqual(sum(entry.get("method") == "GET" for entry in self.requests()), 2)

    def test_peak_update_failure_remains_pending_and_is_retried(self):
        # 山峰更新在正常处理流程中进行，失败进 pending 重试
        # 不预缓存，让活动作为新活动处理（有天气，走山峰更新路径）
        self.scenario["activity"] = dict(self.activity, description=BLOCK + "\n" + MOUNTAINS)
        self.scenario["put_status"] = 500
        self.assertNotEqual(self.sync().returncode, 0)
        self.assertEqual(json.loads(self.state.read_text())["pending"], {"123": False})
        self.scenario.pop("put_status")
        self.clear_requests()
        self.assert_success(self.sync())
        self.assertEqual(self.requests()[-1]["method"], "PUT")
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))

    def test_weather_failure_still_writes_peak_line_and_keeps_pending(self):
        # 天气查询失败不能连带山峰行：山峰/地图等改动先写，天气留 pending 重试
        self.scenario["activity"] = dict(self.activity, description="原备注\n" + MOUNTAINS)
        self.scenario["weather_error"] = True
        result = self.sync("--activity-id", "123")
        self.assertNotEqual(result.returncode, 0)
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"]["description"], "原备注")
        self.assertNotIn("温度", puts[0]["body"]["description"])
        self.assertEqual(json.loads(self.state.read_text())["pending"], {"123": False})

    def test_invalid_reorder_setting_fails_before_requests(self):
        result = self.sync(REORDER_SUMMITBAG="invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REORDER_SUMMITBAG", result.stderr)
        self.assertEqual(self.requests(), [])

    def test_explicit_activity_skips_list_and_cache_survives_preview(self):
        self.assert_success(self.sync("--activity-id", "123"))
        self.assertFalse(any("/athlete/activities?" in entry["url"] for entry in self.requests()))
        before = self.state.read_bytes()
        self.assert_success(self.sync("--force", "--dry-run", "--activity-id", "123"))
        self.assertEqual(self.state.read_bytes(), before)

    def test_symlinked_state_is_rejected_without_requests(self):
        target = self.directory / "target.json"
        target.write_text('{}')
        self.state.symlink_to(target)
        self.assertNotEqual(self.sync().returncode, 0)
        self.assertEqual(target.read_text(), '{}')
        self.assertEqual(self.requests(), [])

    def test_concurrent_run_skips_before_any_api_call(self):
        with (self.directory / ".strava_weather_state.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_success(self.sync())
        self.assertEqual(self.requests(), [])

    def test_missing_authorization_fails_without_opening_a_browser(self):
        (self.directory / ".strava_tokens.json").unlink()
        result = self.sync()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("login", result.stderr)
        self.assertEqual(self.requests(), [])

    def test_domain_signature_skips_weather_but_still_applies_map_style(self):
        # gearaut 已写天气：我方兜底不查天气、不改描述；地图样式仍走我方逻辑
        self.scenario["activity"] = dict(self.activity, description="温度: 20°C\nPowered By www.gearaut.com")
        self.assert_success(self.sync())
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["body"], {"selected_polyline_style": "pace"})

    def test_custom_template_is_selected_from_config_or_environment_and_cli_takes_priority(self):
        self.activity["description"] += "\nhttps://summitbag.com/example"
        (self.directory / "custom.txt").write_text("我的天气 {emoji}\n气温 {t_min:.1f}～{t_max:.1f}°C\n风速 {w_max:.0f} km/h\n")
        config = self.directory / "config.local.json"
        for source in ("config", "environment", "cli"):
            with self.subTest(source=source):
                self.state.unlink(missing_ok=True)
                self.clear_requests()
                configured = "custom.txt" if source == "config" else "missing.txt"
                config.write_text(json.dumps(dict(self.config, weather={"template_file": configured})))
                arguments = ("--template", "custom.txt") if source == "cli" else ()
                environment = {"WEATHER_TEMPLATE_FILE": "missing.txt" if source == "cli" else "custom.txt"} if source != "config" else {}
                self.assert_success(self.sync("--activity-id", "123", *arguments, **environment))
                self.assertEqual(self.requests()[-1]["body"]["description"],
                                 "原备注\n我的天气 🌧️🥵\n气温 22.0～26.0°C\n风速 9 km/h")

    def test_custom_weather_is_detected_from_template_even_with_different_values(self):
        (self.directory / "custom.txt").write_text("气温 {t_min:.1f}～{t_max:.1f}°C")
        self.scenario["activity"] = dict(self.activity, description="原备注\n气温 -2.0～5.0°C\n后记")
        self.assert_success(self.sync("--template", "custom.txt"))
        # 自定义模板天气被识别：不查天气；地图样式仍在一次 PUT 里下发
        self.assertFalse(any(entry["kind"] == "weather" for entry in self.requests()))
        puts = [entry for entry in self.requests() if entry.get("method") == "PUT"]
        self.assertEqual([put["body"] for put in puts], [{"selected_polyline_style": "pace"}])

    def test_force_replaces_custom_weather_and_preserves_surrounding_notes(self):
        (self.directory / "custom.txt").write_text("我的天气 {emoji}\n气温 {t_min:.1f}～{t_max:.1f}°C")
        self.scenario["activity"] = dict(self.activity, description="原备注\n我的天气 🌙\n气温 -2.0～5.0°C\n后记\nhttps://summitbag.com/example")
        self.assert_success(self.sync("--template", "custom.txt", "--force"))
        self.assertEqual(self.requests()[-1]["body"]["description"],
                         "原备注\n后记\n我的天气 🌧️🥵\n气温 22.0～26.0°C")

    def test_forced_custom_weather_with_identical_values_is_a_noop(self):
        (self.directory / "custom.txt").write_text("气温 {t_min:.1f}～{t_max:.1f}°C")
        self.scenario["activity"] = dict(self.activity, name="晨跑 🌧️🥵", description="手写备注\n气温 22.0～26.0°C")
        self.assert_success(self.sync("--template", "custom.txt", "--force"))
        self.assertTrue(any(entry["kind"] == "weather" for entry in self.requests()))
        self.assertFalse(any(entry.get("method") == "PUT" for entry in self.requests()))

    def test_template_errors_fail_before_requests_or_state_changes(self):
        for source in (None, "气温 {unknown}", "气温 {t_min:{t_max}}", ""):
            with self.subTest(source=source):
                path = self.directory / "bad.txt"
                if source is not None:
                    path.write_text(source)
                result = self.sync("--template", "bad.txt")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("模板", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.requests(), [])
                self.assertFalse(self.state.exists())

    def test_force_does_not_append_to_an_unlocatable_domain_block(self):
        self.scenario["activity"] = dict(self.activity, description="原备注\n旧布局 www.gearaut.com\n后记")
        result = self.sync("--force")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("无法定位", result.stderr)
        self.assertFalse(any(entry.get("method") == "PUT" for entry in self.requests()))

    def test_empty_template_argument_fails_before_requests_or_state_changes(self):
        result = self.sync("--template", "")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("模板", result.stderr)
        self.assertEqual(self.requests(), [])
        self.assertFalse(self.state.exists())

    def test_title_emoji_alone_does_not_prevent_description_from_being_added(self):
        self.scenario["activity"] = dict(self.activity, name="晨跑 🌞")
        self.assert_success(self.sync())
        self.assertEqual(self.requests()[-1]["method"], "PUT")

    def test_invalid_weather_response_has_a_clear_error_and_remains_retryable(self):
        self.scenario["weather"] = {"minutely_15": None}
        result = self.sync()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("123", json.loads(self.state.read_text())["pending"])

    def test_invalid_arguments_fail_before_any_api_call(self):
        for arguments in (("--activity-id", ""), ("--activity-id", "abc"),
                          ("--latitude", "91", "--longitude", "0"), ("--latitude", "39.9")):
            with self.subTest(arguments=arguments):
                self.clear_requests()
                self.assertNotEqual(self.sync(*arguments).returncode, 0)
                self.assertEqual(self.requests(), [])

    def test_invalid_state_is_reported_without_replacing_records(self):
        for content in ('{}', '{"version":2,"activities":{"123":"updated"}}', 'not json'):
            with self.subTest(content=content):
                self.clear_requests()
                self.state.write_text(content)
                self.assertNotEqual(self.sync().returncode, 0)
                self.assertEqual(self.state.read_text(), content)
                self.assertEqual(self.requests(), [])

    def batch(self, *ids):
        activities = [dict(self.activity, id=activity_id, description=BLOCK) for activity_id in ids]
        self.scenario["activities"] = activities
        self.scenario["details"] = {str(item["id"]): item for item in activities}
        return activities

    def write_state(self, activities=None, pending=None, last_scan=None):
        self.state.write_text(json.dumps({"version": 2, "activities": activities or {},
                                         "pending": pending or {}, "last_scan": last_scan}))

    def test_batch_pages_past_cached_activity_and_deduplicates_ids(self):
        first, second, third = self.batch(123, 124, 125)
        self.scenario["pages"] = [[first, second], [second, third], []]
        self.state.write_text(json.dumps({"version": 1, "activities": {"123": "updated"}}))
        self.assert_success(self.sync("--page-size", "2"))
        state = json.loads(self.state.read_text())
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["activities"], {"123": "updated", "124": "updated", "125": "updated"})
        details = [entry for entry in self.requests()
                   if entry["method"] == "GET" and "/activities/" in entry["url"] and "/streams?" not in entry["url"]]
        # 123 已缓存，不再拉取详情
        self.assertEqual([entry["url"].rsplit("/", 1)[-1] for entry in details], ["124", "125"])
        pages = [parse_qs(urlsplit(entry["url"]).query) for entry in self.requests() if "/athlete/activities?" in entry["url"]]
        self.assertEqual([page["page"][0] for page in pages], ["1", "2", "3"])
        self.assertEqual(len({page["before"][0] for page in pages}), 1)

    def test_failure_is_retried_outside_next_window_while_new_activity_completes(self):
        self.batch(123, 124, 125)
        self.scenario["get_status_by_id"] = {"124": 500}
        self.assertNotEqual(self.sync().returncode, 0)
        state = json.loads(self.state.read_text())
        self.assertEqual(set(state["activities"]), {"123", "125"})
        self.assertEqual(state["pending"], {"124": False})
        self.scenario["get_status_by_id"] = {}
        self.scenario["activities"] = [dict(self.activity, id=126, description=BLOCK)]
        self.clear_requests()
        self.assert_success(self.sync())
        state = json.loads(self.state.read_text())
        self.assertEqual(set(state["activities"]), {"123", "124", "125", "126"})
        self.assertEqual(state["pending"], {})

    def test_scan_failure_preserves_discovered_queue_and_previous_scan_time(self):
        self.batch(123, 124, 125)
        previous = int(dt.datetime.now(dt.timezone.utc).timestamp()) - 86400
        self.write_state(last_scan=previous)
        self.scenario["list_status_by_page"] = {"2": 500}
        self.assertNotEqual(self.sync("--page-size", "2").returncode, 0)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["last_scan"], previous)
        self.assertEqual(set(state["pending"]), {"123", "124"})
        self.assertEqual(state["activities"], {})
        self.scenario["list_status_by_page"] = {}
        self.assert_success(self.sync("--page-size", "2"))
        state = json.loads(self.state.read_text())
        self.assertGreater(state["last_scan"], previous)
        self.assertEqual(set(state["activities"]), {"123", "124", "125"})

    def test_default_query_covers_downtime_and_overlaps_previous_scan(self):
        self.batch(123)
        previous = int(dt.datetime.now(dt.timezone.utc).timestamp()) - 30 * 86400
        self.write_state(last_scan=previous)
        self.assert_success(self.sync())
        query = parse_qs(urlsplit(self.requests()[0]["url"]).query)
        self.assertEqual(int(query["after"][0]), previous - 7 * 86400 - 1)

    def test_date_backfill_is_inclusive_and_does_not_advance_default_scan(self):
        activities = self.batch(123, 124, 125)
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).replace(hour=0, minute=0, second=0, microsecond=0)
        for item, offset in zip(activities, (0, 2 * 86400 - 1, 2 * 86400)):
            item["start_date"] = (start + dt.timedelta(seconds=offset)).isoformat()
        previous = int(dt.datetime.now(dt.timezone.utc).timestamp()) - 86400
        self.write_state(pending={"999": False}, last_scan=previous)
        self.assert_success(self.sync("--since", start.date().isoformat(), "--until", (start + dt.timedelta(days=1)).date().isoformat()))
        state = json.loads(self.state.read_text())
        self.assertEqual(state["last_scan"], previous)
        self.assertEqual(set(state["activities"]), {"123", "124"})
        self.assertEqual(state["pending"], {"999": False})

    def test_all_history_finds_old_uploads_outside_default_window(self):
        activities = self.batch(123, 124)
        activities[1]["start_date"] = "2010-01-01T00:00:00+00:00"
        self.assert_success(self.sync())
        self.assertEqual(set(json.loads(self.state.read_text())["activities"]), {"123"})
        self.assert_success(self.sync("--all"))
        self.assertEqual(set(json.loads(self.state.read_text())["activities"]), {"123", "124"})

    def test_rate_limit_stops_batch_without_losing_unattempted_ids(self):
        self.batch(123, 124, 125)
        self.scenario["get_status_by_id"] = {"123": 429}
        self.assertNotEqual(self.sync().returncode, 0)
        state = json.loads(self.state.read_text())
        self.assertEqual(set(state["pending"]), {"123", "124", "125"})
        self.assertEqual(state["activities"], {})
        self.assertEqual(len(self.requests()), 2)

    def test_failed_refresh_stops_batch_and_preserves_forced_queue(self):
        self.batch(123, 124, 125)
        cache = self.directory / ".strava_tokens.json"
        original = cache.read_bytes()
        for after, failure, options in (("list", "network", ()), ("detail", "invalid-json", ()),
                                        ("detail", "network", ("--no-reorder-summitbag",))):
            with self.subTest(after=after, options=options):
                cache.write_bytes(original)
                self.clear_requests()
                self.scenario.update(expire_after=after, refresh_failure=failure)
                result = self.sync("--all", "--force", *options)
                self.assertEqual(result.returncode, 1)
                kinds = [entry["kind"] for entry in self.requests()]
                self.assertEqual(kinds, ["strava"] * (1 if after == "list" else 2) + ["refresh"])
                self.assertIn("稍后重试", result.stderr)
                state = json.loads(self.state.read_text())
                self.assertEqual(state["pending"], {"123": True, "124": True, "125": True})
                self.assertEqual(state["activities"], {})

    def test_forced_failure_retries_with_force_on_next_normal_run(self):
        self.batch(123)
        self.write_state(activities={"123": "existing"})
        self.scenario["put_status"] = 500
        self.assertNotEqual(self.sync("--force").returncode, 0)
        self.assertEqual(json.loads(self.state.read_text())["pending"], {"123": True})
        self.scenario.pop("put_status")
        self.clear_requests()
        self.assert_success(self.sync())
        self.assertEqual(self.requests()[-1]["method"], "PUT")
        self.assertEqual(json.loads(self.state.read_text())["pending"], {})

    def test_batch_preview_preserves_scan_progress_and_queue(self):
        self.batch(123, 124, 125)
        self.write_state(activities={"123": "updated"}, pending={"124": False}, last_scan=10)
        before = self.state.read_bytes()
        self.assert_success(self.sync("--dry-run"))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(all(entry.get("method") != "PUT" for entry in self.requests()))

    def test_invalid_batch_arguments_make_no_requests(self):
        for arguments in (("--all", "--since", "2020-01-01"), ("--until", "2020-01-01"),
                          ("--since", "invalid"), ("--since", "2020-02-01", "--until", "2020-01-01"),
                          ("--activity-id", "123", "--all"), ("--page-size", "0"), ("--page-size", "201"),
                          ("--latitude", "39.9", "--longitude", "116.4")):
            with self.subTest(arguments=arguments):
                self.assertNotEqual(self.sync(*arguments).returncode, 0)
                self.assertEqual(self.requests(), [])

    def test_interrupted_initial_scan_keeps_original_query_start(self):
        activities = self.batch(123)
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        activities[0]["start_date"] = dt.datetime.fromtimestamp(now - 20 * 86400, dt.timezone.utc).isoformat()
        self.write_state()
        state = json.loads(self.state.read_text())
        state["scan_from"] = now - 30 * 86400
        self.state.write_text(json.dumps(state))
        self.assert_success(self.sync())
        query = parse_qs(urlsplit(self.requests()[0]["url"]).query)
        self.assertEqual(int(query["after"][0]), state["scan_from"] - 1)
        self.assertEqual(set(json.loads(self.state.read_text())["activities"]), {"123"})


    def prepare_recent_title_activity(self):
        # Yesterday at 07:05 UTC can fall outside the 36-hour title window.
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).replace(second=0, microsecond=0)
        self.activity.update(distance=10033.0, start_date=start.isoformat(),
                             start_date_local=start.replace(tzinfo=None).isoformat() + "Z")
        sample = start.timestamp()
        self.scenario["weather"]["minutely_15"]["time"] = [sample, sample + 900, sample + 1800]

    def test_title_pending_records_recent_activity(self):
        self.prepare_recent_title_activity()
        self.assert_success(self.sync("--activity-id", "123"))
        pending = json.loads((self.directory / ".strava_title_pending.json").read_text())
        self.assertEqual(set(pending["entries"]), {"123"})
        self.assertEqual(pending["entries"]["123"]["sport_type"], "Run")
        self.assertEqual(pending["entries"]["123"]["distance"], 10033.0)

    def test_title_pending_skips_dry_run(self):
        self.prepare_recent_title_activity()
        self.assert_success(self.sync("--activity-id", "123", "--dry-run"))
        self.assertFalse((self.directory / ".strava_title_pending.json").exists())


class WeatherMathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="strava-math-")
        self.addCleanup(temporary.cleanup)
        self.config_root = Path(temporary.name)
        shutil.copy2(ROOT / "config.default.json", self.config_root)
        config_root = patch("weather_template.ROOT", self.config_root)
        config_root.start()
        self.addCleanup(config_root.stop)

    def load_module(self):
        spec = importlib.util.spec_from_file_location("strava_sync", ROOT / "strava_sync.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.ROOT = self.config_root
        return module

    def test_update_uses_snapshot_and_validates_put_response(self):
        module = self.load_module()
        args = module.argparse.Namespace(dry_run=False, reorder_summitbag=True,
                                         weather_template=module.load_template(),
                                         title_config=module.load_config(self.config_root)["title"])
        activity = {"id": 123, "name": "晨跑", "description": "手写备注"}
        with patch.object(module, "put_activity", return_value={"id_str": "999"}) as put, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(module.SyncError):
                module.update_activity(args, activity, description="天气说明")
            put.assert_called_once_with("123", {"description": "手写备注\n天气说明"})
        self.assertEqual(activity["description"], "手写备注")

    def test_current_and_legacy_weather_signatures_are_recognized(self):
        module = self.load_module()
        for signature in ("Not Powered By www.gearaut.com 🍚", "Not Powered By www.gearaut.com 👻",
                          "Powered By www.gearaut.com"):
            for newline in ("\n", "\r\n"):
                with self.subTest(signature=signature, newline=newline):
                    block = BLOCK.replace("Powered By www.gearaut.com", signature).replace("\n", newline)
                    self.assertTrue(module.has_weather("原备注" + newline + block))

    def test_boundaries_interior_extremes_and_invalid_data(self):
        module = self.load_module()
        self.assertEqual(module.interval_extrema([0, 900, 1800], [20, 26, 20], 300, 1500), (22, 26))
        self.assertEqual(module.interval_extrema([0, 900], [-5, -2], 0, 0), (-5, -5))
        for values, start, end in (([None, 26, 20], 300, 1500), ([20, 26, 20], -1, 900), (None, 0, 900)):
            with self.assertRaises(module.SyncError):
                module.interval_extrema([0, 900, 1800], values, start, end)

    def test_forecast_archive_and_cross_day_query_ranges(self):
        module = self.load_module()
        now = dt.datetime(2026, 10, 15, tzinfo=dt.timezone.utc)
        start = dt.datetime(2026, 10, 13, 23, 55, tzinfo=dt.timezone.utc).timestamp()
        url, key = module.weather_url(39.9, 116.4, start, start + 1200, now=now)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(key, "minutely_15")
        self.assertIn("api.open-meteo.com", url)
        self.assertEqual(query["timezone"], ["GMT"])
        self.assertEqual(query["timeformat"], ["unixtime"])
        self.assertEqual(query["end_minutely_15"], ["2026-10-14T00:15"])
        url, key = module.weather_url(39.9, 116.4, start - 864000, start - 864000 + 1200, now=now)
        self.assertEqual(key, "hourly")
        self.assertIn("archive-api.open-meteo.com", url)

    def test_emoji_rules_and_local_clock_are_deterministic(self):
        module = self.load_module()
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).replace(hour=0, minute=0, second=0, microsecond=0)
        activity = {"start_date": start.isoformat(), "start_date_local": start.strftime("%Y-%m-%dT08:00:00Z"), "moving_time": 900}
        for code, emoji in ((0, "🌞"), (2, "⛅"), (3, "☁️"), (45, "🌫️"), (61, "🌧️"), (71, "❄️"), (95, "⛈️")):
            series = {"time": [start.timestamp(), start.timestamp() + 900],
                      "temperature_2m": [20, 20], "apparent_temperature": [20, 20],
                      "relative_humidity_2m": [60, 60], "wind_speed_10m": [3, 3], "weather_code": [code, code]}
            with patch.object(module.urllib.request, "urlopen", return_value=io.StringIO(json.dumps({"hourly": series}))):
                self.assertEqual(module.weather_annotation(activity, (39.9, 116.4))[0], emoji)
        series.update(weather_code=[0, 0], apparent_temperature=[-2, -1], wind_speed_10m=[31, 31])
        activity["start_date_local"] = start.strftime("%Y-%m-%dT00:00:00Z")
        with patch.object(module.urllib.request, "urlopen", return_value=io.StringIO(json.dumps({"hourly": series}))):
            self.assertEqual(module.weather_annotation(activity, (39.9, 116.4))[0], "🌙💨🥶")

    def test_weather_proxy_logs_only_quota_numbers_and_keeps_auth_off_redirects(self):
        module = self.load_module()
        weather = {"proxy_url": "https://weather.example.org", "proxy_token": "synthetic-value"}
        (self.config_root / "config.local.json").write_text(json.dumps({"weather": weather}))
        response = io.StringIO("{}")
        response.headers = {"X-RateLimit-Cost": "2.5", "X-RateLimit-Remaining": "599.0",
                            "X-RateLimit-Window": "60", "X-RateLimit-Reset": "1900000123",
                            "Retry-After": "synthetic-value"}
        output = io.StringIO()
        with patch.object(module.urllib.request, "urlopen", return_value=response) as send, \
                contextlib.redirect_stdout(output):
            module.fetch_weather("https://api.open-meteo.com/v1/forecast?latitude=39.9")
        request = send.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-value")
        redirect = urllib.request.HTTPRedirectHandler().redirect_request(
            request, None, 302, "", {}, "https://other.example.org/")
        self.assertFalse(redirect.has_header("Authorization"))
        for value in ("2.5", "599.0", "60", "1900000123"):
            self.assertIn(value, output.getvalue())
        self.assertNotIn("synthetic-value", output.getvalue())
        self.assertNotIn("latitude", output.getvalue())

    def test_weather_429_uses_reset_for_exhausted_quota_but_not_concurrency(self):
        module = self.load_module()
        for remaining, delay in (("0.0", 7200), ("38", 60)):
            headers = {"X-RateLimit-Reset": "1900007200", "X-RateLimit-Remaining": remaining}
            error = urllib.error.HTTPError("https://example.org", 429, "", headers, None)
            with error, patch.object(module.time, "time", return_value=1900000000):
                self.assertEqual(module.weather_retry_delay(error), delay)

    def test_weather_concurrency_logs_category_without_echoing_response(self):
        module = self.load_module()
        url = "https://api.open-meteo.com/v1/forecast?latitude=39.9"
        body = io.BytesIO(b'{"reason":"Too many concurrent requests","detail":"latitude=39.9"}')
        error = urllib.error.HTTPError(url, 429, "", {}, body)
        output = io.StringIO()
        with patch.object(module.urllib.request, "urlopen", side_effect=[error, io.StringIO("{}")]), \
                patch.object(module.time, "sleep") as sleep, contextlib.redirect_stdout(output):
            self.assertEqual(module.fetch_weather(url), {})
        sleep.assert_called_once_with(60)
        self.assertIn("并发", output.getvalue())
        self.assertNotIn("latitude", output.getvalue())
        self.assertTrue(body.closed)

    def test_weather_429_retries_once_after_delay(self):
        module = self.load_module()
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).replace(hour=0, minute=0, second=0, microsecond=0)
        activity = {"start_date": start.isoformat(), "start_date_local": start.strftime("%Y-%m-%dT08:00:00Z"), "moving_time": 900}
        series = {"time": [start.timestamp(), start.timestamp() + 900],
                  "temperature_2m": [20, 20], "apparent_temperature": [20, 20],
                  "relative_humidity_2m": [60, 60], "wind_speed_10m": [3, 3], "weather_code": [0, 0]}
        calls = []

        def urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise urllib.error.HTTPError(request, 429, "Too Many Requests", {"Retry-After": "120"}, None)
            return io.StringIO(json.dumps({"hourly": series}))

        with patch.object(module.urllib.request, "urlopen", side_effect=urlopen), \
                patch.object(module.time, "sleep") as sleep:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(module.weather_annotation(activity, (39.9, 116.4))[0], "🌞")
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once_with(120)
        self.assertIn("120", buf.getvalue())

    def test_weather_429_twice_stops_batch_with_default_delay(self):
        module = self.load_module()
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).replace(hour=0, minute=0, second=0, microsecond=0)
        activity = {"start_date": start.isoformat(), "start_date_local": start.strftime("%Y-%m-%dT08:00:00Z"), "moving_time": 900}
        calls = []

        def urlopen(request, timeout=None):
            calls.append(request)
            raise urllib.error.HTTPError(request, 429, "Too Many Requests", None, None)

        with patch.object(module.urllib.request, "urlopen", side_effect=urlopen), \
                patch.object(module.time, "sleep") as sleep:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(module.StopBatchError):
                    module.weather_annotation(activity, (39.9, 116.4))
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once_with(60)
        self.assertIn("60", buf.getvalue())

    def test_weather_401_does_not_retry(self):
        module = self.load_module()
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).replace(hour=0, minute=0, second=0, microsecond=0)
        activity = {"start_date": start.isoformat(), "start_date_local": start.strftime("%Y-%m-%dT08:00:00Z"), "moving_time": 900}
        calls = []

        def urlopen(request, timeout=None):
            calls.append(request)
            raise urllib.error.HTTPError(request, 401, "Unauthorized", None, None)

        with patch.object(module.urllib.request, "urlopen", side_effect=urlopen), \
                patch.object(module.time, "sleep") as sleep:
            with self.assertRaises(module.StopBatchError):
                module.weather_annotation(activity, (39.9, 116.4))
        self.assertEqual(len(calls), 1)
        sleep.assert_not_called()

    def test_trail_sample_selection_includes_extremes_and_time_spread(self):
        module = self.load_module()
        # 6 小时越野，每 30 分钟一个点，海拔先升后降，最高点在中间偏后
        altitudes = [1000, 1200, 1500, 1800, 2100, 2300, 2200, 2000,
                     1700, 1400, 1200, 1050, 1000]
        samples = [(39.9 + i * 0.01, 116.4 + i * 0.01, alt, i * 1800)
                   for i, alt in enumerate(altitudes)]
        selected = module.select_track_samples(samples)
        elapsed = [sample[3] for sample in selected]
        # 每 10 分钟一个目标时刻；轨迹点每 30 分钟一个，去重后全部 13 个点入选
        self.assertEqual(elapsed, [i * 1800 for i in range(13)])
        self.assertIn(5 * 1800, elapsed)  # 最高点 2300 米
        # 短越野 40 分钟：起点、最高点、终点
        short = [(39.9, 116.4, 1000, 0), (39.91, 116.41, 1600, 1200),
                 (39.92, 116.42, 1100, 2400)]
        self.assertEqual([s[3] for s in module.select_track_samples(short)], [0, 1200, 2400])
        # 无海拔时只按每 10 分钟采样加起终点
        no_alt = [(39.9, 116.4, None, 0), (39.91, 116.41, None, 3600),
                  (39.92, 116.42, None, 7200)]
        self.assertEqual([s[3] for s in module.select_track_samples(no_alt)], [0, 3600, 7200])
        # 密集轨迹：1 小时每分钟一个点，采样为 0/600/.../3600 加最高最低点
        dense = [(39.9, 116.4, 100 + (500 if i == 17 else 0) - (50 if i == 43 else 0), i * 60)
                 for i in range(61)]
        self.assertEqual([s[3] for s in module.select_track_samples(dense)],
                         [0, 600, 1020, 1200, 1800, 2400, 2580, 3000, 3600])
        # 无时间或点太少返回空，调用方退回单点
        self.assertEqual(module.select_track_samples([(39.9, 116.4, 1000, None)]), [])
        self.assertEqual(module.select_track_samples([(39.9, 116.4, 1000, 0)]), [])
        self.assertEqual(module.select_track_samples([]), [])

    def test_sample_selection_preserves_track_order_and_first_ties(self):
        module = self.load_module()
        samples = [(30, i, height, elapsed) for i, (height, elapsed) in enumerate([
            (3, 100), (4, 610), (4, 590), (9, None), (7, 610), (0, 6000),
            (4, 1200), (4, 1200), (7, 5400), (4, 200)])]
        self.assertEqual(module.select_track_samples(samples), [samples[i] for i in (0, 1, 4, 5, 6, 8, 9)])

    def test_long_track_sample_search_limits_distance_checks(self):
        module = self.load_module()
        samples = [(30, 110, None, i) for i in range(3601)]
        with patch.object(module, "abs", wraps=abs, create=True) as distance:
            selected = module.select_track_samples(samples)
        self.assertEqual(selected, samples[::600])
        self.assertLessEqual(distance.call_count, 2 * len(selected))

    def test_trail_weather_uses_summit_cold_snow_and_elevation(self):
        module = self.load_module()
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        activity = {"start_date": start.isoformat(),
                    "start_date_local": start.strftime("%Y-%m-%dT08:00:00Z"), "moving_time": 7200}
        samples = [(39.90, 116.40, 1000, 0), (39.95, 116.45, 2200, 3600),
                   (40.00, 116.50, 1100, 7200)]
        base = start.timestamp()

        def series(temp, apparent, humidity, wind, code):
            return {"hourly": {"time": [base, base + 3600, base + 7200],
                               "temperature_2m": [temp] * 3,
                               "apparent_temperature": [apparent] * 3,
                               "relative_humidity_2m": [humidity] * 3,
                               "wind_speed_10m": [wind] * 3, "weather_code": [code] * 3}}

        payload = [series(10, 8, 50, 5, 0), series(-5, -12, 80, 35, 71),
                   series(12, 10, 45, 6, 0)]
        urls = []

        def urlopen(request, timeout=None):
            urls.append(request if isinstance(request, str) else request.full_url)
            return io.StringIO(json.dumps(payload))

        with patch.object(module.urllib.request, "urlopen", side_effect=urlopen):
            emoji, description = module.track_weather_annotation(activity, samples)
        self.assertIn("❄️", emoji)
        self.assertIn("💨", emoji)  # 山顶风速 35
        self.assertIn("🥶", emoji)  # 山顶体感 -12
        self.assertIn("-5.00°C - 12.00°C", description)
        query = parse_qs(urlsplit(urls[0]).query)
        self.assertEqual(query["latitude"], ["39.9,39.95,40.0"])
        self.assertEqual(query["longitude"], ["116.4,116.45,116.5"])
        self.assertEqual(query["elevation"], ["1000,2200,1100"])

    def test_trail_weather_interpolates_and_validates_payload(self):
        module = self.load_module()
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        activity = {"start_date": start.isoformat(),
                    "start_date_local": start.strftime("%Y-%m-%dT08:00:00Z"), "moving_time": 3600}
        samples = [(39.9, 116.4, 1000, 0), (39.95, 116.45, 2000, 1800)]
        base = start.timestamp()
        payload = [
            {"hourly": {"time": [base, base + 3600], "temperature_2m": [0, 10],
                        "apparent_temperature": [0, 10], "relative_humidity_2m": [50, 50],
                        "wind_speed_10m": [3, 3], "weather_code": [0, 0]}},
            {"hourly": {"time": [base, base + 3600], "temperature_2m": [None, -10],
                        "apparent_temperature": [-2, -12], "relative_humidity_2m": [70, 70],
                        "wind_speed_10m": [8, 8], "weather_code": [71, 71]}},
        ]
        with patch.object(module.urllib.request, "urlopen",
                          return_value=io.StringIO(json.dumps(payload))):
            emoji, description = module.track_weather_annotation(activity, samples)
        # 温度采样值 0 与 -10（左格缺失取右格），范围含山顶冷端
        self.assertIn("-10.00°C - 0.00°C", description)
        self.assertIn("❄️", emoji)
        for bad in ({"hourly": {}}, payload[:1]):
            with patch.object(module.urllib.request, "urlopen",
                              return_value=io.StringIO(json.dumps(bad))):
                with self.assertRaises(module.SyncError):
                    module.track_weather_annotation(activity, samples)

    def test_history_skips_unchanged_pages_and_saves_new_work_before_failure(self):
        module = self.load_module()
        path = self.config_root / "state.json"
        path.write_text(json.dumps({"version": 1, "activities": {str(i): "updated" for i in range(1, 6)}}))
        state = module.load_state(path)
        args = module.argparse.Namespace(activity_id=None, all=True, since=None, until_timestamp=None,
                                         page_size=2, force=False, dry_run=False)
        pages = [[{"id": i}, {"id": i + 1}] for i in (1, 3, 5)]
        with patch.object(module, "read_strava", side_effect=[*pages, module.SyncError("中断")]), \
                patch.object(module, "save_state", wraps=module.save_state) as save:
            with self.assertRaisesRegex(module.SyncError, "中断"):
                module.discover(args, state, path, 1760900000)
        durable = json.loads(path.read_text())
        self.assertEqual(durable["version"], 2)
        self.assertEqual(durable["pending"], {"6": False})
        self.assertEqual(save.call_count, 2)

    def test_completed_records_are_saved_before_next_activity_starts(self):
        module = self.load_module()
        with tempfile.TemporaryDirectory(prefix="strava-state-") as directory:
            root = Path(directory)
            shutil.copy2(ROOT / "config.default.json", root)
            (root / "config.local.json").write_text(json.dumps(
                {"strava": {"client_id": "offline", "client_secret": "offline"}}))
            activities = [{"id": 123}, {"id": 124}]
            calls = []

            def process(args, activity_id, completed, force):
                durable = json.loads((root / ".strava_weather_state.json").read_text())
                calls.append(activity_id)
                if activity_id == "123":
                    self.assertEqual(set(durable["pending"]), {"123", "124"})
                    self.assertIsInstance(durable["last_scan"], int)
                    return "existing"
                self.assertEqual(durable["activities"], {"123": "existing"})
                self.assertEqual(durable["pending"], {"124": False})
                raise KeyboardInterrupt  # Simulate interruption before the next item finishes.

            with patch.object(module, "ROOT", root), patch.object(module, "read_strava", return_value=activities), \
                    patch.object(module, "process_activity", side_effect=process), patch.object(module.sys, "argv", ["sync"]):
                with self.assertRaises(KeyboardInterrupt):
                    module.main()
            self.assertEqual(calls, ["123", "124"])
            self.assertEqual(json.loads((root / ".strava_weather_state.json").read_text())["pending"], {"124": False})

    def test_migration_and_save_keep_more_than_128_completed_records(self):
        module = self.load_module()
        with tempfile.TemporaryDirectory(prefix="strava-state-") as directory:
            path = Path(directory) / "state.json"
            activities = {str(value): "updated" for value in range(1, 141)}
            path.write_text(json.dumps({"version": 1, "activities": activities}))
            state = module.load_state(path)
            module.save_state(path, state)
            self.assertEqual(module.load_state(path)["activities"], activities)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
