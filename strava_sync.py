#!/usr/bin/env python3
"""Discover activity batches and durably synchronize missing weather."""

import argparse
from bisect import bisect_left, bisect_right
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import urllib.error
from urllib.parse import urlencode, urlsplit

from activity_update import build_updates, print_preview
from strava_api import SyncError, StopBatchError, check_config, put_activity, read_strava, usage_tracker
from weather_template import has_weather, load_template
from project_config import load_config, read_json
from title_sync import activity_id_str, record_title_pending


def peak_helpers():
    """Lazily import peak matching; returns None trio if unavailable."""
    try:
        from peaks import SPORT_RULES, format_peak_line, match_peaks, update_peak_line
    except ImportError:
        return None
    return SPORT_RULES, format_peak_line, match_peaks, update_peak_line


ROOT = Path(__file__).resolve().parent
FIELDS = ("temperature_2m", "apparent_temperature", "relative_humidity_2m", "wind_speed_10m")
VARIABLES = ",".join(FIELDS + ("weather_code",))
# 只在持有同步锁时短等一次，长时间限流交给之后的同步。
WEATHER_RETRY_DELAY_SECONDS = 60
WEATHER_RETRY_MAX_DELAY_SECONDS = 300


class WeatherPause(StopBatchError):
    def __init__(self, until, origin):
        self.retry = {"until": until, "origin": origin}
        reset = dt.datetime.fromtimestamp(until, dt.timezone.utc).isoformat()
        super().__init__(f"Open-Meteo HTTP 429，retry_at={until}，请在 {reset} 后重试")


def weather_limit_reason(error):
    """只识别已知错误，避免把回显的请求参数写入日志。"""
    from http.client import HTTPException

    try:
        payload = json.loads(error.read(4096))
    except (ValueError, OSError, HTTPException):
        return None
    reason = payload.get("reason") if isinstance(payload, dict) else None
    if isinstance(reason, str):
        for prefix, label in (("Too many concurrent requests", "并发过高"),
                              ("Minutely API request limit exceeded", "分钟额度耗尽"),
                              ("Hourly API request limit exceeded", "小时额度耗尽"),
                              ("Daily API request limit exceeded", "每日额度耗尽")):
            if reason.startswith(prefix):
                return label
    return None


def log_weather_quota(response, origin):
    headers = getattr(response, "headers", None) or {}
    values = []
    if getattr(response, "code", None) == 429:
        values.append(weather_limit_reason(response) or "限流")
    for name in ("X-RateLimit-Cost", "X-RateLimit-Remaining", "X-RateLimit-Window",
                 "X-RateLimit-Reset", "Retry-After"):
        value = headers.get(name, "").strip()
        if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", value):
            values.append(f"{name}={value}")
    if values or origin:
        route = "Worker" if origin else "直连"
        print(f"→ Open-Meteo ({route})", *values)


def weather_retry_delay(error):
    """并发过高也可能返回 429，只有额度耗尽时才按窗口重置时间等待。"""
    headers = error.headers or {}
    retry = headers.get("Retry-After", "").strip()
    if re.fullmatch(r"[0-9]{1,9}", retry):
        return max(1, int(retry))
    remaining = headers.get("X-RateLimit-Remaining", "").strip()
    reset = headers.get("X-RateLimit-Reset", "").strip()
    if re.fullmatch(r"0+(?:\.0+)?", remaining) and re.fullmatch(r"[0-9]{1,10}", reset):
        delay = math.ceil(int(reset) - time.time())
        if delay > 0:
            return delay
    return WEATHER_RETRY_DELAY_SECONDS


class BudgetPause(SyncError):
    pass


def require_budget(usage):
    if usage is not None:
        ok, reason = usage.check_budget(bulk=True)
        if not ok:
            raise BudgetPause(reason)


def private_open(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise SyncError("处理记录和锁必须为当前用户拥有的普通文件，不能使用链接")
    os.fchmod(fd, 0o600)
    return fd


def load_state(path):
    try:
        fd = private_open(path, os.O_RDONLY)
    except FileNotFoundError:
        return {"version": 2, "activities": {}, "pending": {}, "last_scan": None, "scan_from": None}
    with os.fdopen(fd, encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, dict):
        raise SyncError("处理记录格式错误，请检查 .strava_weather_state.json")
    if type(data.get("version")) is not int or data["version"] not in (1, 2):
        raise SyncError("处理记录版本无效，请检查 .strava_weather_state.json")
    activities = data.get("activities")
    if not isinstance(activities, dict) or any(
            not re.fullmatch(r"[1-9][0-9]*", key) or status not in ("updated", "existing", "indoor", "gone")
            for key, status in activities.items()):
        raise SyncError("处理记录格式错误，请检查 .strava_weather_state.json")
    if data["version"] == 1:
        return {"version": 2, "activities": activities, "pending": {}, "last_scan": None, "scan_from": None}
    pending = data.get("pending")
    if (not isinstance(pending, dict) or "last_scan" not in data
            or any(not re.fullmatch(r"[1-9][0-9]*", key) or type(force) is not bool for key, force in pending.items())
            or any(value is not None and (type(value) is not int or value < 0)
                   for value in (data["last_scan"], data.get("scan_from")))):
        raise SyncError("处理记录格式错误，请检查 .strava_weather_state.json")
    state = {"version": 2, "activities": activities, "pending": pending,
             "last_scan": data["last_scan"], "scan_from": data.get("scan_from")}
    retry = data.get("weather_retry")
    if retry is not None:
        if (not isinstance(retry, dict) or not isinstance(retry.get("origin"), str)
                or type(retry.get("until")) is not int or not 0 <= retry["until"] < 10**10):
            raise SyncError("天气重试时间无效，请检查 .strava_weather_state.json")
        if retry["until"] > time.time():
            state["weather_retry"] = retry
    return state


def save_state(path, state):
    fd, temporary = tempfile.mkstemp(prefix=".strava_weather_state.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(json.dumps(state, indent=2))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def interval_extrema(times, values, start, end):
    if (not isinstance(times, (list, tuple)) or not isinstance(values, (list, tuple))
            or not times or len(times) != len(values) or any(not numeric(time) for time in times)
            or any(left >= right for left, right in zip(times, times[1:]))
            or start > end or start < times[0] or end > times[-1]):
        raise SyncError("天气采样未覆盖完整活动时段或时间序列无效")

    def interpolate(time):
        index = bisect_left(times, time)
        if times[index] == time:
            value = values[index]
            if not numeric(value):
                raise SyncError("活动时段内天气数据缺失")
            return value
        left, right = values[index - 1:index + 1]
        if not numeric(left) or not numeric(right):
            raise SyncError("活动边界天气数据缺失")
        return left + (right - left) * (time - times[index - 1]) / (times[index] - times[index - 1])

    samples = values[bisect_left(times, start):bisect_right(times, end)]
    if any(not numeric(value) for value in samples):
        raise SyncError("活动时段内天气数据缺失")
    samples = list(samples) + [interpolate(start), interpolate(end)]
    return min(samples), max(samples)


def weather_url(latitude, longitude, start, end, now=None, elevation=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    parameters = {"latitude": latitude, "longitude": longitude, "timezone": "GMT",
                  "timeformat": "unixtime", "temperature_unit": "celsius", "wind_speed_unit": "kmh"}
    if elevation is not None:
        # 多坐标时 latitude/longitude/elevation 均为逗号分隔，Open-Meteo 返回数组；
        # 传实际海拔让山顶温度按海拔做统计降尺度，而不是网格平均海拔。
        parameters["elevation"] = elevation
    if start < (now - dt.timedelta(days=5)).timestamp():
        key, endpoint = "hourly", "https://archive-api.open-meteo.com/v1/archive"
        parameters.update(start_date=dt.datetime.fromtimestamp(start, dt.timezone.utc).date().isoformat(),
                          end_date=dt.datetime.fromtimestamp(math.ceil(end / 3600) * 3600, dt.timezone.utc).date().isoformat())
    else:
        key, endpoint = "minutely_15", "https://api.open-meteo.com/v1/forecast"
        parameters.update(start_minutely_15=dt.datetime.fromtimestamp(math.floor(start / 900) * 900, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M"),
                          end_minutely_15=dt.datetime.fromtimestamp(math.ceil(end / 900) * 900, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M"))
    parameters[key] = VARIABLES
    return endpoint + "?" + urlencode(parameters), key


def coordinates(value):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        latitude, longitude = value
        if numeric(latitude) and numeric(longitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return latitude, longitude
    return None


def fetch_weather(url):
    """Fetch the same weather payload directly or via the configured Worker."""
    import urllib.request

    config = load_config(ROOT)
    weather = config["weather"]
    origin = weather["proxy_url"].rstrip("/")
    request = url
    if origin:
        parts = urlsplit(url)
        request = urllib.request.Request(origin + parts.path + "?" + parts.query,
                                         headers={"User-Agent": "update-strava-weather/1.0"})
        request.add_unredirected_header("Authorization", "Bearer " + weather["proxy_token"])

    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=config["http"]["weather_timeout_seconds"]) as response:
                log_weather_quota(response, origin)
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                log_weather_quota(error, origin)
            if error.code == 429:
                delay = weather_retry_delay(error)
                if attempt or delay > WEATHER_RETRY_MAX_DELAY_SECONDS:
                    raise WeatherPause(math.ceil(time.time() + delay), origin) from None
                print(f"⏳ Open-Meteo 429，等待 {delay} 秒后重试")
                time.sleep(delay)
                continue
            if error.code in (401, 403):
                raise StopBatchError(f"Open-Meteo HTTP {error.code}，停止本轮处理，待处理记录已保留") from None
            raise SyncError(f"Open-Meteo 请求失败（状态码 {error.code}），未记录成功，下次可重试") from None
        except (urllib.error.URLError, OSError, ValueError):
            raise SyncError("Open-Meteo 请求失败，未记录成功，下次可重试") from None


def activity_window(activity):
    try:
        start_date = dt.datetime.fromisoformat(activity["start_date"].replace("Z", "+00:00"))
        local_start = dt.datetime.fromisoformat(activity["start_date_local"].replace("Z", "+00:00")).replace(tzinfo=None)
        duration = activity["moving_time"]
        if start_date.tzinfo is None or not numeric(duration) or duration < 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise SyncError("活动缺少有效的 start_date、start_date_local 或 moving_time") from None
    return start_date.timestamp(), local_start, duration


def weather_emoji(codes, ranges, local_start, duration):
    if any(code in (95, 96, 99) for code in codes):
        emoji = "⛈️"
    elif any(71 <= code <= 77 or code in (85, 86) for code in codes):
        emoji = "❄️"
    elif any(51 <= code <= 67 or 80 <= code <= 82 for code in codes):
        emoji = "🌧️"
    elif any(code in (45, 48) for code in codes):
        emoji = "🌫️"
    else:
        local_end = local_start + dt.timedelta(seconds=duration)
        night = duration < 12 * 3600 and all(
            moment.hour >= 20 or moment.hour < 5 for moment in (local_start, local_end))
        emoji = "🌙" if night else "☁️" if 3 in codes else "⛅" if 2 in codes else "🌞"
    if ranges["wind_speed_10m"][1] > 30:
        emoji += "💨"
    if ranges["apparent_temperature"][1] > 30:
        emoji += "🥵"
    if ranges["apparent_temperature"][0] < 0:
        emoji += "🥶"
    return emoji


def render_weather(ranges, emoji, template):
    temperature, apparent, humidity, wind = (ranges[field] for field in FIELDS)
    template = template if template is not None else load_template()
    description = template.render(dict(t_min=temperature[0], t_max=temperature[1],
                                       at_min=apparent[0], at_max=apparent[1],
                                       h_min=humidity[0], h_max=humidity[1],
                                       w_min=wind[0], w_max=wind[1], emoji=emoji))
    return emoji, description


def weather_annotation(activity, location, template=None):
    start, local_start, duration = activity_window(activity)
    end = start + duration
    url, key = weather_url(*location, start, end)
    payload = fetch_weather(url)
    series = payload.get(key, {}) if isinstance(payload, dict) else {}
    if not isinstance(series, dict):
        raise SyncError("Open-Meteo 未返回有效天气序列，未记录成功")
    times = series.get("time", [])
    ranges = {field: interval_extrema(times, series.get(field, []), start, end) for field in FIELDS}
    first, last = max(0, bisect_right(times, start) - 1), bisect_right(times, end)
    weather_codes = series.get("weather_code", [])
    if (not isinstance(weather_codes, list) or len(weather_codes) != len(times)
            or any(not numeric(code) for code in weather_codes[first:last])):
        raise SyncError("活动时段内 weather_code 缺失")
    emoji = weather_emoji(weather_codes[first:last], ranges, local_start, duration)
    return render_weather(ranges, emoji, template)


def select_track_samples(samples):
    """Pick weather points along the track: every 10 minutes of elapsed time,
    plus start, end, highest and lowest points.

    samples are (latitude, longitude, altitude, elapsed_seconds) in track order.
    Returns [] when the track cannot support sampling; the caller then falls
    back to the single start point.
    """
    usable = [sample for sample in samples if numeric(sample[3])]
    if len(usable) < 2:
        return []
    # Keep the first track position for duplicate times. Compare the original
    # indices on ties, including when the stream arrived out of time order.
    first_at = {}
    for index, sample in enumerate(usable):
        first_at.setdefault(sample[3], index)
    times = sorted(first_at)
    chosen = {0, len(usable) - 1}
    target = 0
    while target <= times[-1]:
        right = bisect_left(times, target)
        nearby = times[max(0, right - 1):right + 1]
        closest = min(nearby, key=lambda t: (abs(t - target), first_at[t]))
        chosen.add(first_at[closest])
        target += 600
    with_altitude = [i for i, sample in enumerate(usable) if numeric(sample[2])]
    if with_altitude:
        chosen.add(max(with_altitude, key=lambda i: usable[i][2]))
        chosen.add(min(with_altitude, key=lambda i: usable[i][2]))
    return [usable[i] for i in sorted(chosen)]


def sample_series_value(times, values, moment):
    """Interpolated numeric weather value at a moment; None when unavailable."""
    if (not isinstance(times, list) or not isinstance(values, list)
            or not times or len(times) != len(values)):
        return None
    if moment <= times[0]:
        return values[0] if numeric(values[0]) else None
    if moment >= times[-1]:
        return values[-1] if numeric(values[-1]) else None
    index = bisect_left(times, moment)
    if times[index] == moment:
        return values[index] if numeric(values[index]) else None
    left, right = values[index - 1], values[index]
    if not numeric(left) or not numeric(right):
        return left if numeric(left) else (right if numeric(right) else None)
    span = times[index] - times[index - 1]
    return left + (right - left) * (moment - times[index - 1]) / span if span else left


def sample_series_code(times, codes, moment):
    """Nearest weather code at a moment; codes are categorical, never interpolated."""
    if (not isinstance(times, list) or not isinstance(codes, list)
            or not times or len(times) != len(codes)):
        return None
    index = bisect_left(times, moment)
    candidates = [i for i in (index - 1, index) if 0 <= i < len(times)]
    if not candidates:
        return None
    nearest = min(candidates, key=lambda i: abs(times[i] - moment))
    return codes[nearest] if numeric(codes[nearest]) else None


def track_weather_annotation(activity, samples, template=None):
    """Weather from several track points, each at the time the athlete was there.

    One Open-Meteo request carries every sample coordinate and altitude; ranges
    and the emoji aggregate across samples so summit cold, ridge wind and snow
    are represented instead of only the start point.
    """
    start, local_start, duration = activity_window(activity)
    end = start + max(sample[3] for sample in samples)
    latitudes = ",".join(str(sample[0]) for sample in samples)
    longitudes = ",".join(str(sample[1]) for sample in samples)
    elevation = (",".join(str(sample[2]) for sample in samples)
                 if all(numeric(sample[2]) for sample in samples) else None)
    url, key = weather_url(latitudes, longitudes, start, end, elevation=elevation)
    payload = fetch_weather(url)
    if not isinstance(payload, list) or len(payload) != len(samples):
        raise SyncError("Open-Meteo 未返回有效天气序列，未记录成功")
    collected = {field: [] for field in FIELDS}
    codes = []
    for sample, location in zip(samples, payload):
        series = location.get(key, {}) if isinstance(location, dict) else {}
        if not isinstance(series, dict):
            continue
        times = series.get("time", [])
        moment = start + sample[3]
        for field in FIELDS:
            value = sample_series_value(times, series.get(field, []), moment)
            if value is not None:
                collected[field].append(value)
        code = sample_series_code(times, series.get("weather_code", []), moment)
        if code is not None:
            codes.append(code)
    if any(not collected[field] for field in FIELDS) or not codes:
        raise SyncError("Open-Meteo 未返回有效天气序列，未记录成功")
    ranges = {field: (min(collected[field]), max(collected[field])) for field in FIELDS}
    emoji = weather_emoji(codes, ranges, local_start, duration)
    return render_weather(ranges, emoji, template)


def update_activity(args, activity, emoji="", description="", peak_line="", reorder_only=False,
                    map_style="", commute_fix=False, visibility_fix=False):
    updates = build_updates(
        activity, template=args.weather_template, title_config=args.title_config,
        emoji=emoji, description=description, peak_line=peak_line,
        reorder_enabled=args.reorder_summitbag, reorder_only=reorder_only, map_style=map_style,
        commute_fix=commute_fix, visibility_fix=visibility_fix)
    if not updates:
        print("⏭️ 没有需要提交的变化，不更新")
        return "existing" if reorder_only else "updated"
    print_preview(activity, updates)
    if args.dry_run:
        print("→ DRY_RUN=1，仅预览不更新")
        return "updated"
    activity_id = activity_id_str(activity)
    print(f"→ 正在更新活动 {activity_id} ...")
    response = put_activity(activity_id, updates)
    if activity_id_str(response) != activity_id:
        raise SyncError("Strava 写入响应的活动 ID 不一致，未记录成功")
    print("✅ 更新成功")
    print("  name       :", response.get("name"))
    print("  description:", response.get("description"))
    return "updated"


def get_streams(activity_id, multipoint=False):
    keys = "latlng,altitude,time" if multipoint else "latlng"
    streams = read_strava("streams", activity_id, allow_missing=True,
                          extra={"STRAVA_STREAM_KEYS": keys})
    if not isinstance(streams, dict):
        raise SyncError("Strava 坐标流格式无效")
    return streams


def stream_data(streams, key):
    stream = streams.get(key) or {}
    data = (stream.get("data") or []) if isinstance(stream, dict) else []
    if not isinstance(data, list):
        raise SyncError("Strava 坐标流格式无效")
    return data


def track_coordinates(streams):
    return [tuple(point) for point in stream_data(streams, "latlng") if coordinates(point)]


def get_track_points(activity_id):
    """Fetch full GPS track from the streams API. Returns [(lat, lon)] or []."""
    return track_coordinates(get_streams(activity_id))


def track_samples(streams):
    """Aligned (latitude, longitude, altitude, elapsed) for valid GPS points."""
    altitude = stream_data(streams, "altitude")
    elapsed = stream_data(streams, "time")
    samples = []
    for index, point in enumerate(stream_data(streams, "latlng")):
        coord = coordinates(point)
        if coord is None:
            continue
        samples.append((coord[0], coord[1],
                        altitude[index] if index < len(altitude) and numeric(altitude[index]) else None,
                        elapsed[index] if index < len(elapsed) and numeric(elapsed[index]) else None))
    return samples


def compute_peak_line(activity_id, activity, get_points=None):
    """Match peaks against the offline DB. Returns the peak line or ""."""
    helpers = peak_helpers()
    if helpers is None:
        return ""
    SPORT_RULES, format_peak_line, match_peaks, _ = helpers
    sport_type = str(activity.get("sport_type", ""))
    if sport_type not in SPORT_RULES:
        return ""
    try:
        points = get_points() if get_points is not None else get_track_points(activity_id)
    except (SyncError, OSError, ValueError) as error:
        print(f"⚠️ 活动 {activity_id} 轨迹获取失败，跳过山峰匹配：{error}")
        return ""
    if len(points) < 2:
        return ""
    matched = match_peaks(points, sport_type)
    if not matched:
        return ""
    line = format_peak_line(matched)
    print(f"⛰️ 活动 {activity_id} 匹配到 {len(matched)} 座山峰")
    return line


def map_style_for(args, activity):
    """返回要设置的地图样式：越野跑、徒步和步行不设置；有功率数据用功率样式，否则用配速样式。"""
    config = getattr(args, "map_style", None)
    if not config or not config.get("enabled"):
        return ""
    if str(activity.get("sport_type", "")) in ("TrailRun", "Hike", "Walk"):
        return ""
    for key in ("average_watts", "weighted_average_watts"):
        value = activity.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return config.get("power", "")
    return config.get("no_power", "")


def compute_weather(args, activity, activity_id, multipoint, activity_streams, track_points):
    """算天气块（标题图标 + 描述块）；失败抛 SyncError，由调用方决定先写什么。"""
    emoji = description = None
    if multipoint and args.latitude is None:
        # 所有运动统一算法：沿轨迹每 10 分钟一个点，起点/终点/最高/最低点
        # 强制加入，每点取到达时刻的天气。轨迹不可用时退回起点单点。
        try:
            samples = select_track_samples(track_samples(activity_streams()))
        except (SyncError, OSError, ValueError):
            samples = []
        if samples:
            emoji, description = track_weather_annotation(activity, samples, args.weather_template)
    if emoji is None:
        location = coordinates([args.latitude, args.longitude]) if args.latitude is not None else coordinates(activity.get("start_latlng"))
        if location is None:
            location = next(iter(track_points()), None)
        if location is None:
            raise SyncError(f"活动 {activity_id} 无有效 GPS 坐标，请提供 --latitude 和 --longitude 后重试")
        emoji, description = weather_annotation(activity, location, args.weather_template)
    return emoji, description


def process_activity(args, activity_id, activities, force=False):
    cached = activity_id in activities
    if not force and cached and (not args.reorder_summitbag or activities[activity_id] == "indoor"):
        print(f"⏭️ 活动 {activity_id} 已处理，跳过详情和天气查询")
        return None
    activity = read_strava("get", activity_id)
    if not isinstance(activity, dict) or activity_id_str(activity) != activity_id:
        raise SyncError("Strava 返回的活动与请求 ID 不一致")
    if activity.get("trainer") or str(activity.get("sport_type", "")).startswith("Virtual"):
        print(f"⏭️ 活动 {activity_id} 为室内活动，跳过")
        return "indoor"
    for key in ("name", "description", "sport_type"):
        if activity.get(key) is not None and not isinstance(activity[key], str):
            raise SyncError(f"Strava 活动字段 {key} 格式无效")
    # 覆盖范围（weather.override_gearaut 打开时）：越野跑 + 大于 20km 的骑行，
    # gearaut 已写天气也用轨迹多点算法重算替换；其余活动 gearaut 主写、我方兜底。
    override = (getattr(args, "override_gearaut", False)
                and (str(activity.get("sport_type", "")) == "TrailRun"
                     or (str(activity.get("sport_type", "")) in ("Ride", "EBikeRide")
                         and numeric(activity.get("distance"))
                         and activity["distance"] > 20000)))
    multipoint = getattr(args, "track_multipoint", True) or override
    existing_weather = has_weather(activity.get("description"), args.weather_template)
    needs_weather = override or force or not existing_weather
    if needs_weather and args.weather_retry_until > time.time():
        raise WeatherPause(args.weather_retry_until, args.weather_origin)
    # 只有真要算多点天气时才拉海拔、时间流；只做山峰匹配时坐标流就够。
    streams_multipoint = multipoint and args.latitude is None and needs_weather
    streams_cache, streams_error = None, None

    def activity_streams():
        nonlocal streams_cache, streams_error
        if streams_error is not None:
            raise streams_error
        if streams_cache is None:
            try:
                streams_cache = get_streams(activity_id, streams_multipoint)
            except (SyncError, OSError, ValueError) as error:
                streams_error = error
                raise
        return streams_cache

    def track_points():
        return track_coordinates(activity_streams())

    # Cache successful and failed track reads for every consumer in this activity:
    # peak matching and the location fallback use coordinates, multipoint weather
    # additionally uses altitude and elapsed time from the same streams request.
    peak_line = compute_peak_line(activity_id, activity, track_points) if args.reorder_summitbag else ""
    # 通勤步：≤10km 的非通勤骑行攒通勤+静音改动（VirtualRide 在上方按室内跳过，不到这里）
    commute_config = getattr(args, "commute_config", None) or {}
    commute_enabled = bool(commute_config.get("enabled"))
    commute_max_m = float(commute_config.get("max_distance_km", 10)) * 1000
    commute_fix = (commute_enabled
                   and str(activity.get("sport_type", "")) in ("Ride", "EBikeRide")
                   and (activity.get("distance") or 0) <= commute_max_m
                   and not activity.get("commute"))
    # 可见性：通勤骑行且尚未「只有你」的，visibility=only_me 随本次 PUT 一起提交。
    # 通勤 = 到站时已是通勤，或本轮会被标成通勤（≤10km 待翻）：只看 commute_fix
    # 会漏记到站已标通勤的（2026-11-10 活动 20920035302），只看距离会漏记
    # 超 10km 的通勤骑行（2026-12-02 活动 21202704503，10.033km）。
    # 判定放在天气分支之前：天气已处理、无其它待改项时也会走到 PUT，
    # visibility 是 updates 里唯一的改动时同样会发 PUT，不会被提前返回跳过。
    visibility_fix = (commute_enabled
                      and str(activity.get("sport_type", "")) in ("Ride", "EBikeRide")
                      and (activity.get("commute") or commute_fix)
                      and activity.get("visibility") != "only_me")
    map_style = map_style_for(args, activity)
    if not needs_weather:
        # 天气已由 gearaut 或我方写好（我方是兜底）：天气步跳过，
        # 山峰/地图/通勤/可见性的改动攒成一次 PUT；无改动时脚本返回 existing。
        # 覆盖范围内的活动不走这里，走下方 else 分支重算替换。
        status = update_activity(args, activity, peak_line=peak_line, reorder_only=True,
                                 map_style=map_style, commute_fix=commute_fix,
                                 visibility_fix=visibility_fix)
        if status == "existing":
            print(f"⏭️ 活动 {activity_id} 天气已处理，无其它待改项")
            record_title_pending(activity, args.dry_run, root=ROOT)
            return None if cached else "existing"
    else:
        emoji = description = None
        try:
            emoji, description = compute_weather(args, activity, activity_id, multipoint,
                                                 activity_streams, track_points)
        except SyncError:
            # 天气失败不连带山峰/通勤/可见性：先把这些改动写出去（地图样式
            # 随这次写出，单独只有地图样式时不值得多发一次 PUT），
            # 再抛错让活动留 pending，天气下轮重试时补上。
            ancillary = build_updates(
                activity, template=args.weather_template, title_config=args.title_config,
                peak_line=peak_line, reorder_enabled=args.reorder_summitbag,
                reorder_only=True, map_style=map_style, commute_fix=commute_fix,
                visibility_fix=visibility_fix)
            if set(ancillary) - {"selected_polyline_style"}:
                update_activity(args, activity, peak_line=peak_line, reorder_only=True,
                                map_style=map_style, commute_fix=commute_fix,
                                visibility_fix=visibility_fix)
            raise
        status = update_activity(args, activity, emoji, description, peak_line=peak_line,
                                 map_style=map_style, commute_fix=commute_fix,
                                 visibility_fix=visibility_fix)
    # 标题已定稿：36 小时内新活动记入标题同步缓存（旧活动补扫不记）。
    record_title_pending(activity, args.dry_run, root=ROOT)
    return status


def enqueue(state, activity_id, force):
    """Return whether this activity added work or upgraded an existing retry."""
    pending = state["pending"]
    if activity_id in pending:
        if not force or pending[activity_id]:
            return False
    elif not force and activity_id in state["activities"]:
        return False
    pending[activity_id] = force
    return True


def discover(args, state, state_path, now, usage=None):
    if args.activity_id is not None:
        enqueue(state, args.activity_id, args.force)
        if not args.dry_run and args.activity_id in state["pending"]:
            save_state(state_path, state)
        return [args.activity_id] if args.activity_id in state["pending"] else []

    incremental = not args.all and args.since is None
    before = min(now, args.until_timestamp) if args.until_timestamp is not None else now
    if args.all:
        after = 0
    elif args.since is not None:
        after = args.since_timestamp
    else:
        if state["last_scan"] is not None and state["last_scan"] > now:
            raise SyncError("上次扫描时间晚于当前时间，请检查系统时钟和处理记录")
        after = state["scan_from"]
        if after is None:
            after = max(0, (state["last_scan"] if state["last_scan"] is not None else now) - args.lookback_days * 86400)
        state["scan_from"] = after
        if not args.dry_run:
            save_state(state_path, state)
    if after >= before:
        raise SyncError("查询起点必须早于本轮查询上限")

    page, found = 1, {}
    while True:
        require_budget(usage)
        batch = read_strava("list", arguments=(str(args.page_size),), extra={
            "STRAVA_PAGE": str(page), "STRAVA_AFTER": str(max(0, after - 1)), "STRAVA_BEFORE": str(before),
        })
        if not isinstance(batch, list) or len(batch) > args.page_size:
            raise SyncError("Strava 活动列表格式无效")
        ids = []
        for activity in batch:
            activity_id = activity_id_str(activity) if isinstance(activity, dict) else ""
            if not re.fullmatch(r"[1-9][0-9]*", activity_id):
                raise SyncError("Strava 活动列表包含无效 ID，扫描进度未推进")
            ids.append(activity_id)
        if len(batch) == args.page_size and not any(activity_id not in found for activity_id in ids):
            raise SyncError("Strava 分页未推进，扫描进度未推进，请稍后重试")
        changed = False
        for activity_id in ids:
            found[activity_id] = None
            if enqueue(state, activity_id, args.force):
                changed = True
        # The first page also persists a possible v1 migration.
        if ids and not args.dry_run and (page == 1 or changed):
            save_state(state_path, state)
        if len(batch) < args.page_size:
            break
        page += 1
    if incremental:
        state["last_scan"] = before
        state["scan_from"] = None
        if not args.dry_run:
            save_state(state_path, state)
    selected = list(state["pending"]) if incremental else [activity_id for activity_id in found if activity_id in state["pending"]]
    print(f"→ 扫描到 {len(found)} 条活动，本轮待处理 {len(selected)} 条")
    return selected


def parse_args():
    parser = argparse.ArgumentParser(description="批量增量同步 Strava 活动天气，失败活动保留到队列")
    try:
        config = load_config(ROOT)
    except ValueError as error:
        parser.exit(1, f"❌ {error}\n")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--activity-id", help="只处理指定活动，不查询列表")
    scope.add_argument("--all", action="store_true", help="分页补扫全部历史")
    scope.add_argument("--since", help="从此 UTC 日期开始补扫，格式 YYYY-MM-DD")
    parser.add_argument("--until", help="补扫截止 UTC 日期，包含当天；需与 --since 配合")
    parser.add_argument("--page-size", type=int, default=config["sync"]["page_size"], help="每页活动数，默认取 sync.page_size，范围 1–200")
    parser.add_argument("--force", action="store_true", help="重算查询范围内活动，室内活动仍跳过")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不写活动、队列或扫描进度")
    parser.add_argument("--template", default=config["weather"]["template_file"] or None,
                        help="天气描述模板，优先于 WEATHER_TEMPLATE_FILE；相对路径以仓库根目录为准")
    ordering = parser.add_mutually_exclusive_group()
    ordering.add_argument("--reorder-summitbag", dest="reorder_summitbag", action="store_const", const="1",
                          default=str(int(config["weather"]["reorder_summitbag"])), help="离线库匹配山峰并放到天气前（默认开启）")
    ordering.add_argument("--no-reorder-summitbag", dest="reorder_summitbag", action="store_const", const="0",
                          help="关闭山峰匹配，已处理活动按 ID 跳过")
    parser.add_argument("--latitude", type=float, help="指定单条活动的纬度")
    parser.add_argument("--longitude", type=float, help="指定单条活动的经度")
    args = parser.parse_args()
    try:
        check_config(config)
        read_json(ROOT / ".strava_tokens.json", private=True)
    except ValueError as error:
        parser.exit(1, f"❌ {error}\n")
    args.title_config = config["title"]
    args.usage = usage_tracker(config, ROOT) if args.activity_id is None else None
    args.lookback_days = config["sync"]["lookback_days"]
    args.map_style = config["map_style"]
    args.commute_config = config.get("commute", {})
    args.track_multipoint = config["weather"]["track_multipoint"]
    args.override_gearaut = config["weather"]["override_gearaut"]
    args.weather_origin = config["weather"]["proxy_url"].rstrip("/")
    args.dry_run = args.dry_run or os.environ.get("DRY_RUN") == "1"
    if args.template is not None and not args.template.strip():
        parser.error("--template 必须指定天气模板文件路径")
    if args.reorder_summitbag not in ("0", "1"):
        parser.error("REORDER_SUMMITBAG 必须为 0 或 1")
    args.reorder_summitbag = args.reorder_summitbag == "1"
    if args.activity_id is not None and not re.fullmatch(r"[1-9][0-9]*", args.activity_id):
        parser.error("--activity-id 必须为正整数")
    if not 1 <= args.page_size <= 200:
        parser.error("--page-size 必须在 1–200 之间")
    if (args.latitude is None) != (args.longitude is None) or (
            args.latitude is not None and (args.activity_id is None or coordinates([args.latitude, args.longitude]) is None)):
        parser.error("经纬度必须与 --activity-id 一起使用，并同时提供有效的 --latitude 和 --longitude")
    if args.until is not None and args.since is None:
        parser.error("--until 需与 --since 一起使用")
    args.since_timestamp = args.until_timestamp = None
    try:
        if args.since is not None:
            since = dt.date.fromisoformat(args.since)
            until = dt.date.fromisoformat(args.until) if args.until is not None else None
            if until is not None and until < since:
                raise ValueError
            args.since_timestamp = int(dt.datetime.combine(since, dt.time.min, dt.timezone.utc).timestamp())
            if until is not None:
                args.until_timestamp = int(dt.datetime.combine(until + dt.timedelta(days=1), dt.time.min, dt.timezone.utc).timestamp())
            if args.since_timestamp >= dt.datetime.now(dt.timezone.utc).timestamp():
                raise ValueError
    except (ValueError, OverflowError):
        parser.error("日期范围无效：使用 YYYY-MM-DD，起点须早于当前时间，截止日期不得早于起点")
    return args


def main():
    args = parse_args()
    os.umask(0o077)
    try:
        args.weather_template = load_template(args.template)
        fd = private_open(ROOT / ".strava_weather_state.lock", os.O_RDWR | os.O_CREAT)
        with os.fdopen(fd, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("⏭️ 已有 sync 正在运行，本次跳过")
                return 0
            state_path = ROOT / ".strava_weather_state.json"
            state = load_state(state_path)
            retry = state.get("weather_retry", {})
            args.weather_retry_until = retry["until"] if retry.get("origin") == args.weather_origin else 0
            usage = args.usage
            require_budget(usage)
            selected = discover(args, state, state_path, int(dt.datetime.now(dt.timezone.utc).timestamp()), usage)
            completed, failures, cleared_404 = 0, 0, 0
            for activity_id in selected:
                require_budget(usage)
                try:
                    status = process_activity(args, activity_id, state["activities"], state["pending"][activity_id])
                except (SyncError, OSError, ValueError) as error:
                    if "HTTP 404" in str(error):
                        # 活动已删除或账号无访问权限：记为 gone 并移出队列，
                        # 否则每轮 sync 的列表扫描都会重新把它入队，反复白耗配额
                        if not args.dry_run:
                            state["activities"][activity_id] = "gone"
                            state["pending"].pop(activity_id, None)
                            save_state(state_path, state)
                        cleared_404 += 1
                        print(f"🗑️ 活动 {activity_id} 返回 404，已从待处理队列清除")
                        continue
                    failures += 1
                    if isinstance(error, WeatherPause) and not args.dry_run:
                        state["weather_retry"] = error.retry
                        save_state(state_path, state)
                        # 补扫驱动器从本轮日志末尾读取重试时间。
                        sys.stdout.flush()
                    print(f"❌ 活动 {activity_id}: {error}", file=sys.stderr)
                    if isinstance(error, StopBatchError):
                        break
                    continue
                completed += 1
                if not args.dry_run:
                    if status is not None:
                        state["activities"][activity_id] = status
                    state["pending"].pop(activity_id)
                    save_state(state_path, state)
            verb = "预览完成" if args.dry_run else "完成"
            summary = f"→ 本轮{verb} {completed} 条，失败 {failures} 条"
            if cleared_404:
                summary += f"，404 清除 {cleared_404} 条"
            summary += f"，待处理队列 {len(state['pending'])} 条"
            print(summary)
            return 1 if failures else 0
    except BudgetPause as error:
        print(f"⏸️ {error}，扫描进度和待处理队列保留", file=sys.stderr)
        return 4
    except (SyncError, OSError, ValueError) as error:
        print(f"❌ {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
