#!/usr/bin/env python3
"""Strava 标题同步到佳明（国际区 COM + 国区 CN）。

以 Strava 活动标题为准（实时取），只去掉 12 个天气/冷热 emoji 后写进
佳明活动名；只改活动名，不动其它字段。

对应关系：Strava 的 external_id 是 garmin_ping_xxx 设备号、不是佳明活动 id，
所以 Strava→佳明只能靠开始时间 + 距离匹配（实测：开始时间分秒不差，
距离偏差约 3 米；放宽后同一天、且开始时间差 ≤30 分钟或距离差 ≤1000 米
即算同一趟）。类型不再是匹配条件：
两边分类口径不同是常态（例如 Strava TrailRun 对佳明 hiking、Run 对
trail_running）；类型只在多个候选时作优先参考。

两个入口：
- 本模块直接运行 = 每日同步：读 .strava_title_pending.json（流水线在
  strava_sync.process_activity 里记），逐条处理，改完删条目。
- title_backfill.py = 全量补扫：共用 sync_one，分页拉全部 Strava 活动。

佳明侧用 garth（client.connectapi，内部 api=True 才带 Authorization；
client.get("connectapi", ...) 不带 Authorization 会 403，绝不用）。
国际区 token：db/accounts/account_a/garth_token.enc；
国区 token：db/accounts/account_a_cn/garth_token.enc（salt 与国际区相同）。
国区 GET 不回开始时间/距离，核验走列表接口。
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from project_config import load_config
from strava_api import read_strava
from weather_template import WEATHER_EMOJIS

ROOT = Path(__file__).resolve().parent
LOCAL_TZ = ZoneInfo("Asia/Shanghai")
PENDING_FILENAME = ".strava_title_pending.json"
PENDING_MAX_AGE_SECONDS = 36 * 3600  # 只记 36 小时内新活动
# 标题同步匹配窗口（2026-12-05 放宽）：同一天，且开始时间差 ≤1800 秒
# 或距离差 ≤1000 米。两项是“或”关系：手表漏记一段、或两边计时差几分钟，
# 仍是同一趟。时间/距离差得特别大的（几十分钟且几公里）仍不自动匹配。
START_WINDOW_S = 1800
DIST_WINDOW_M = 1000
VERIFY_ATTEMPTS = 3
VERIFY_DELAY_S = 5
TITLE_STRIP_EMOJIS = WEATHER_EMOJIS + ("🌥️",)
# 去掉 12 个天气/冷热 emoji：每个后面可跟一个变体选择符 U+FE0F（Strava 标题里
# 常写作 🥵️ 这种带 FE0F 的形式；表里有的带、有的不带，两边都要认），
# 否则去掉 emoji 后会残留一个看不见的 ️。
STRIP_RE = re.compile("|".join(
    re.escape(emoji.rstrip("\uFE0F")) + "\uFE0F?" for emoji in TITLE_STRIP_EMOJIS))
FAILURE_JOB_ID = "strava-title-sync-daily"
FAILURE_JOB_TITLE = "Strava 标题同步"
FAILURE_QUEUE_PATH = Path("~/workspace/failure-queue/failed.jsonl").expanduser()
DEFAULT_LOG_DIR = Path("~/workspace/strava-title-sync").expanduser()
GARMIN_PROJECT = Path(os.environ.get("GARMIN_PROJECT", "~/workspace/garmin-sync-coros")).expanduser()
GARMIN_SCRIPTS = GARMIN_PROJECT / "scripts"
COM_TOKEN_PATH = GARMIN_PROJECT / "db/accounts/account_a/garth_token.enc"
CN_TOKEN_PATH = GARMIN_PROJECT / "db/accounts/account_a_cn/garth_token.enc"
PULL_PY = Path("~/workspace/garmin-data/pull.py").expanduser()
ACTIVITY_LIST_PATH = "/activitylist-service/activities/search/activities"
ACTIVITY_PATH = "/activity-service/activity/{activity_id}"
PROFILE_PATH = "/userprofile-service/socialProfile"

# Strava sport_type -> 佳明 activityType.typeKey（只认表里的，表外不匹配）。
STRAVA_TO_GARMIN_TYPE = {
    "Run": "running",
    "TrailRun": "trail_running",
    "Hike": "hiking",
    "Walk": "walking",
    "Ride": "cycling",
    "EBikeRide": "e_bike_fitness_cycling",
    "VirtualRide": "virtual_cycling",
    "Swim": "lap_swimming",
}


class TitleSyncError(Exception):
    pass


class GarminError(Exception):
    pass


class StravaRateLimit(Exception):
    """Strava 429（只认 HTTP 状态码，绝不全文搜 "429"）。"""


def log(message, log_file=None):
    line = f"[{dt.datetime.now(LOCAL_TZ).strftime('%H:%M:%S')}] {message}"
    print(line, flush=True)
    if log_file is not None:
        with open(log_file, "a", encoding="utf-8") as output:
            output.write(line + "\n")


def clean_title(name):
    """只去掉 12 个天气/冷热 emoji，其余一律不动；多余空白并成一个空格；
    两端残留的孤立变体选择符/零宽连接符一并清掉（emoji 去掉后留下的）。"""
    if not isinstance(name, str):
        return ""
    cleaned = STRIP_RE.sub("", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.strip("\uFE0F\u200D").strip()


def strava_garmin_type(sport_type):
    return STRAVA_TO_GARMIN_TYPE.get(str(sport_type))


def strava_start(activity):
    """Strava 开始时间（转成北京时间）。start_date 是真 UTC，优先用它；
    没有时用 start_date_local（本地墙钟，Strava 会在后面补一个假 Z）。"""
    utc = activity.get("start_date")
    if utc:
        try:
            parsed = dt.datetime.fromisoformat(str(utc).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(LOCAL_TZ)
    local = activity.get("start_date_local")
    if local:
        try:
            parsed = dt.datetime.fromisoformat(str(local).rstrip("Z"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=LOCAL_TZ)
        return parsed.astimezone(LOCAL_TZ)
    return None


def _parse_garmin_time(raw):
    if raw is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(raw).replace(" ", "T").rstrip("Z"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=LOCAL_TZ)
    return parsed.astimezone(LOCAL_TZ)


def garmin_start(record):
    """佳明记录的开始时间（转成北京时间）。列表接口给 startTimeLocal（墙钟），
    pull.py 给 start_local（墙钟）；startTimeGMT 是真 UTC，作兜底。"""
    for key in ("startTimeLocal", "start_local"):
        start = _parse_garmin_time(record.get(key))
        if start is not None:
            return start
    raw = record.get("startTimeGMT")
    if raw:
        try:
            parsed = dt.datetime.fromisoformat(
                str(raw).replace(" ", "T").replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(LOCAL_TZ)
    return None


def normalize_garmin_record(record):
    """pull.py 形状和列表接口形状统一成 {id, name, type, start, distance_m}。
    解析失败返回 None。"""
    if not isinstance(record, dict):
        return None
    activity_id = record.get("activity_id", record.get("activityId"))
    if activity_id is None:
        return None
    start = garmin_start(record)
    if start is None:
        return None
    type_key = (record.get("activityType") or {}).get("typeKey") or record.get("type")
    distance_km = record.get("distance_km")
    if distance_km is not None:
        try:
            distance_m = float(distance_km) * 1000
        except (TypeError, ValueError):
            return None
    elif record.get("distance") is not None:
        try:
            distance_m = float(record["distance"])
        except (TypeError, ValueError):
            return None
    else:
        return None
    return {"id": str(activity_id),
            "name": record.get("name", record.get("activityName")),
            "type": type_key, "start": start, "distance_m": distance_m,
            "raw": record}


def match_garmin_activity(strava, records):
    """按同一天 +（开始时间或距离）匹配佳明活动，不再要求类型一致。
    strava = {"start": aware datetime, "distance_m": float,
              "garmin_type": str|None}。命中条件：开始时间的本地日期相同
    （两边都是北京时间墙钟，直接比 .date()），且开始时间差 ≤1800 秒
    或距离差 ≤1000 米。garmin_type 只作多个候选时的优先参考：
    类型一致的排在前面；没有类型一致的、或类型未知，也不影响匹配。
    返回命中的原始记录；无候选、或前两名完全平局（无法区分）返回 None。"""
    return _match_normalized_garmin_activity(
        strava, (normalize_garmin_record(record) for record in records or []))


def _match_normalized_garmin_activity(strava, records):
    start = strava.get("start")
    distance_m = strava.get("distance_m")
    garmin_type = strava.get("garmin_type")
    if start is None or distance_m is None:
        return None
    candidates = []
    for normalized in records:
        if normalized is None:
            continue
        if normalized["start"].date() != start.date():
            continue
        start_delta = abs((normalized["start"] - start).total_seconds())
        dist_delta = abs(normalized["distance_m"] - float(distance_m))
        if start_delta <= START_WINDOW_S or dist_delta <= DIST_WINDOW_M:
            type_mismatch = 0 if (garmin_type
                                 and normalized["type"] == garmin_type) else 1
            candidates.append((type_mismatch, start_delta, dist_delta, normalized["raw"]))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    if (len(candidates) > 1 and candidates[0][0] == candidates[1][0]
            and candidates[0][1] == candidates[1][1]
            and candidates[0][2] == candidates[1][2]):
        return None
    return candidates[0][3]


class PendingStore:
    """标题同步待处理清单：{version, entries: {strava_id: {...}}}，原子写入。"""

    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        entries = data.get("entries")
        return entries if isinstance(entries, dict) else {}

    def save(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".strava_title_pending.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump({"version": 1, "entries": entries}, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def record(self, activity):
        activity_id = activity_id_str(activity)
        if not re.fullmatch(r"[1-9][0-9]*", activity_id):
            return False
        entries = self.load()
        entry = entries.get(activity_id, {})
        entry.update({
            "start_date": activity.get("start_date"),
            "start_date_local": activity.get("start_date_local"),
            "distance": activity.get("distance"),
            "sport_type": activity.get("sport_type"),
            "queued_at": int(time.time()),
            "attempts": entry.get("attempts", 0),
            "last_error": entry.get("last_error"),
        })
        entries[activity_id] = entry
        self.save(entries)
        return True

    def remove(self, activity_id):
        entries = self.load()
        if str(activity_id) in entries:
            del entries[str(activity_id)]
            self.save(entries)

    def mark_failed(self, activity_id, error):
        entries = self.load()
        entry = entries.get(str(activity_id))
        if entry is None:
            return 0
        entry["attempts"] = entry.get("attempts", 0) + 1
        entry["last_error"] = str(error)[:500]
        self.save(entries)
        return entry["attempts"]


def record_title_pending(activity, dry_run=False, root=None):
    """流水线在活动处理成功、标题定稿后调用。只记 36 小时内新活动；
    缺字段、过期、写失败都静默跳过，绝不影响同步本身。"""
    if dry_run:
        return False
    try:
        start = strava_start(activity)
        if start is None:
            return False
        age = (dt.datetime.now(LOCAL_TZ) - start).total_seconds()
        if age < 0 or age > PENDING_MAX_AGE_SECONDS:
            return False
        if activity.get("distance") is None or not activity.get("sport_type"):
            return False
        return PendingStore(Path(root or ROOT) / PENDING_FILENAME).record(activity)
    except Exception as error:  # noqa: BLE001 - 缓存绝不能拖垮同步
        print(f"⚠️ 标题缓存记入失败（不影响同步）：{error}", file=sys.stderr)
        return False


def report_failure(path, job_id, job_title, error, attempt=3):
    """按统一失败队列协议追加一条（job 失败 3 次后通知人工）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"job_id": job_id, "job_title": job_title,
             "failed_at": dt.datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),
             "attempt": attempt, "error": str(error)[:500]}
    with open(path, "a", encoding="utf-8") as output:
        output.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


# ---------------- Strava 读取（复用同步请求与令牌刷新） ----------------

def activity_id_str(activity):
    """活动 ID 的规范字符串形式：Strava 2026-11-13 起在活动与运动员上加了 id_str
    字段（官方变更日志原话：供处理不了 64 位整数的应用使用）。活动 ID 自 2020 年
    起就是 64 位整数，本地一直按 Python 整数原样处理、无截断；这里优先用 id_str，
    让字符串键与日志在任何环节都不依赖数值精度，缺失时回落到 str(id)。"""
    if not isinstance(activity, dict):
        return ""
    return activity.get("id_str") or str(activity.get("id", ""))


def strava_read_strava(command, activity_id=None, extra=None, arguments=()):
    return read_strava(command, activity_id, extra=extra, arguments=arguments)


def fetch_strava_activity(activity_id):
    """GET 单条 Strava 活动。404 返回 None；429 抛 StravaRateLimit。"""
    try:
        activity = strava_read_strava("get", str(activity_id))
    except Exception as error:
        if "HTTP 404" in str(error):
            return None
        if "HTTP 429" in str(error):
            # check_api_status 只依据 curl 返回的 HTTP 状态码报错。
            raise StravaRateLimit(str(error)) from error
        raise
    return activity if isinstance(activity, dict) else None


def list_strava_activities(before, page_size=200, after=0):
    """分页拉 Strava 活动（最新在前）。返回全部活动列表。"""
    activities = []
    page = 1
    while True:
        batch = strava_read_strava("list", arguments=(str(page_size),), extra={
            "STRAVA_PAGE": str(page), "STRAVA_AFTER": str(max(0, after)),
            "STRAVA_BEFORE": str(before),
        })
        if not isinstance(batch, list):
            raise TitleSyncError("Strava 活动列表格式无效")
        activities.extend(batch)
        if len(batch) < page_size:
            break
        page += 1
    return activities


# ---------------- 佳明 garth 客户端 ----------------

def _garth_token_salt():
    config_path = GARMIN_PROJECT / "config.local.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    accounts = {item.get("id"): item for item in config.get("accounts", [])}
    for account_id in ("account_a_cn", "account_a"):
        salt = (accounts.get(account_id) or {}).get("garmin", {}).get("token_salt")
        if salt:
            return salt
    raise GarminError("garmin-sync-coros 配置里没有可用的 token_salt")


def _build_garth_client(domain, token_path):
    """新建独立 garth Client（不用全局 client，避免 COM/CN 域名互相覆盖）。
    读写一律用 client.connectapi（内部 api=True 才带 Authorization）。"""
    sys.path.insert(0, str(GARMIN_SCRIPTS))
    from garmin.garth_auth import load_garth
    from garmin.garth_token_store import read_encrypted_token
    salt = _garth_token_salt()
    garth = load_garth()
    client = garth.Client()
    client.configure(domain=domain, timeout=30, retries=2)
    try:
        client.loads(read_encrypted_token(str(token_path), salt))
    except Exception as error:
        raise GarminError(f"读取佳明 token 失败 {token_path}：{type(error).__name__}") from error
    try:
        _ = client.username  # 触发校验 / OAuth2 自动刷新
    except Exception as error:
        raise GarminError(f"佳明 token 校验失败（{domain}）：{type(error).__name__}") from error
    return client


def _http_status(error):
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None) if response is not None else None


class GarthActivityClient:
    """一侧佳明账号的活动改名客户端：records 是已拉取的原始记录列表
    （pull.py 形状或列表接口形状），find/current_name 只查缓存，
    rename 发 PUT 并回读核验。日期和 ID 索引按需构建，替换 records 时失效，
    名字始终读取原始记录以保留改名和续跑覆盖的结果。"""

    def __init__(self, domain, token_path, records=None):
        self.domain = domain
        self.token_path = Path(token_path)
        self.client = _build_garth_client(domain, token_path)
        self.records = list(records or [])

    @property
    def records(self):
        return self._records

    @records.setter
    def records(self, records):
        self._records = records
        self._records_by_day = None
        self._records_by_id = None

    def find(self, start, distance_m, garmin_type):
        if start is None or distance_m is None:
            return None
        if self._records_by_day is None:
            by_day = {}
            for record in self.records:
                normalized = normalize_garmin_record(record)
                if normalized is not None:
                    by_day.setdefault(normalized["start"].date(), []).append({
                        "start": normalized["start"], "distance_m": normalized["distance_m"],
                        "type": normalized["type"], "raw": record})
            self._records_by_day = by_day
        return _match_normalized_garmin_activity(
            {"start": start, "distance_m": distance_m, "garmin_type": garmin_type},
            self._records_by_day.get(start.date(), ()))

    def _records_with_id(self, activity_id):
        if self._records_by_id is None:
            by_id = {}
            for record in self.records:
                if isinstance(record, dict):
                    key = str(record.get("activity_id", record.get("activityId")))
                    by_id.setdefault(key, []).append(record)
            self._records_by_id = by_id
        return self._records_by_id.get(str(activity_id), ())

    def current_name(self, activity_id):
        for record in self._records_with_id(activity_id):
            return record.get("name", record.get("activityName"))
        return None

    def list_page(self, start, limit):
        return self.client.connectapi(ACTIVITY_LIST_PATH,
                                      params={"start": str(start), "limit": str(limit)})

    def load_all_records(self, page_size=100, max_pages=None):
        """分页拉全量列表（最新在前），每条带 _index（在全量里的位置，
        供国区改名后用列表窗口回读核验）。"""
        records = []
        start = 0
        pages = 0
        while True:
            page = self.list_page(start, page_size)
            if not isinstance(page, list):
                raise GarminError("佳明活动列表格式无效")
            for offset, record in enumerate(page):
                if isinstance(record, dict):
                    record["_index"] = start + offset
                    records.append(record)
            pages += 1
            if len(page) < page_size:
                break
            if max_pages is not None and pages >= max_pages:
                break
            start += page_size
        self.records = records
        return records

    def _update_cached_name(self, activity_id, new_name):
        for record in self._records_with_id(activity_id):
            if "name" in record:
                record["name"] = new_name
            if "activityName" in record:
                record["activityName"] = new_name

    def _cached_index(self, activity_id):
        for record in self._records_with_id(activity_id):
            return record.get("_index")
        return None

    def _verify_cn(self, activity_id, new_name):
        """国区核验走列表接口：在缓存位置开一扇 1 条的窗口重读；
        位置对不上（列表移动了）时退回 GET 看活动名。"""
        index = self._cached_index(activity_id)
        if index is not None:
            try:
                page = self.list_page(index, 1)
                if (isinstance(page, list) and page
                        and str(page[0].get("activityId")) == str(activity_id)):
                    return page[0].get("activityName") == new_name
            except Exception:  # noqa: BLE001 - 退回 GET 核验
                pass
        dto = self.client.connectapi(ACTIVITY_PATH.format(activity_id=activity_id))
        return isinstance(dto, dict) and dto.get("activityName") == new_name

    def _verify(self, activity_id, new_name):
        if self.domain == "garmin.cn":
            return self._verify_cn(activity_id, new_name)
        dto = self.client.connectapi(ACTIVITY_PATH.format(activity_id=activity_id))
        return isinstance(dto, dict) and dto.get("activityName") == new_name

    def rename(self, activity_id, new_name):
        """PUT 最小体改名并回读核验；成功后回写可能刷新过的 token。
        国区读侧有几秒延迟：首次回读不一致时等 5 秒再读，最多 3 次，
        避免把已改好的名字误判成失败。"""
        path = ACTIVITY_PATH.format(activity_id=activity_id)
        try:
            self.client.connectapi(path, method="PUT", json={
                "activityId": int(activity_id), "activityName": new_name})
        except Exception as error:
            if _http_status(error) == 429:
                raise GarminError(f"佳明 PUT 429（{self.domain} 活动 {activity_id}）") from error
            raise GarminError(
                f"佳明 PUT 改名失败（{self.domain} 活动 {activity_id}）：{type(error).__name__}") from error
        verified = False
        for attempt in range(VERIFY_ATTEMPTS):
            try:
                verified = self._verify(activity_id, new_name)
            except Exception:  # noqa: BLE001 - 核验读失败也重试
                verified = False
            if verified:
                break
            if attempt < VERIFY_ATTEMPTS - 1:
                time.sleep(VERIFY_DELAY_S)
        if not verified:
            raise GarminError(f"佳明改名后回读不一致（{self.domain} 活动 {activity_id}）")
        self._update_cached_name(activity_id, new_name)
        self.persist_token()
        return True

    def persist_token(self):
        sys.path.insert(0, str(GARMIN_SCRIPTS))
        from garmin.garth_token_store import write_encrypted_token
        write_encrypted_token(str(self.token_path), _garth_token_salt(), self.client.dumps())


def build_com_client(records=None):
    return GarthActivityClient("garmin.com", COM_TOKEN_PATH, records)


def build_cn_client(records=None):
    if not CN_TOKEN_PATH.exists():
        raise GarminError(f"国区 token 未生成：{CN_TOKEN_PATH}")
    return GarthActivityClient("garmin.cn", CN_TOKEN_PATH, records)


def fetch_com_records_via_pull(days):
    """每日同步用 pull.py（account_a）拉最近几天的国际区活动。"""
    result = subprocess.run(
        [sys.executable, str(PULL_PY), "--days", str(days), "--account", "account_a"],
        capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise TitleSyncError(f"pull.py 失败：{result.stderr.strip()[:200]}")
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise TitleSyncError(f"pull.py 输出不是 JSON：{error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("activities"), list):
        raise TitleSyncError("pull.py 输出缺少 activities")
    return data["activities"]


# ---------------- 单条同步（每日同步与补扫共用） ----------------

def sync_one(strava_activity, com, cn, put_interval=0.0, dry_run=False):
    """处理一条 Strava 活动。com 必须给；cn 为 None 表示国区未配置（终端状态，
    不算失败）。dry_run 只比对不 PUT，改名记为 would_rename。
    返回 {"status", "com", "cn", "error", "puts", "cleaned_title"}。"""
    outcome = {"status": "failed", "com": "skipped", "cn": "skipped",
               "error": None, "puts": 0,
               "cleaned_title": clean_title(strava_activity.get("name", "")),
               "com_id": None, "cn_id": None}
    cleaned = outcome["cleaned_title"]
    if not cleaned:
        outcome.update(status="skipped_empty")
        return outcome
    start = strava_start(strava_activity)
    try:
        distance_m = float(strava_activity.get("distance"))
    except (TypeError, ValueError):
        distance_m = None
    garmin_type = strava_garmin_type(strava_activity.get("sport_type"))
    side_results = {}
    for side, client in (("com", com), ("cn", cn)):
        if client is None:
            side_results[side] = "unconfigured"
            continue
        try:
            matched = client.find(start, distance_m, garmin_type)
        except Exception as error:  # noqa: BLE001 - 单侧失败不拖垮另一侧
            side_results[side] = "failed"
            outcome["error"] = outcome["error"] or f"{side}: {error}"
            continue
        if matched is None:
            side_results[side] = "no_match"
            continue
        activity_id = matched.get("activity_id", matched.get("activityId"))
        outcome[f"{side}_id"] = str(activity_id)
        try:
            if client.current_name(activity_id) == cleaned:
                side_results[side] = "skipped_equal"
                continue
            if dry_run:
                side_results[side] = "would_rename"
                continue
            client.rename(activity_id, cleaned)
            outcome["puts"] += 1
            if put_interval:
                time.sleep(put_interval)
            side_results[side] = "renamed"
        except Exception as error:  # noqa: BLE001 - 单侧失败不拖垮另一侧
            side_results[side] = "failed"
            outcome["error"] = outcome["error"] or f"{side} 活动 {activity_id}: {error}"
    outcome["com"], outcome["cn"] = side_results["com"], side_results["cn"]
    results = set(side_results.values())
    if "failed" in results:
        outcome["status"] = "failed"
    elif "renamed" in results:
        outcome["status"] = "renamed"
    elif "would_rename" in results:
        outcome["status"] = "would_rename"
    elif results <= {"skipped_equal"}:
        outcome["status"] = "skipped_equal"
    else:
        outcome["status"] = "no_match"
    return outcome


# ---------------- 每日同步入口 ----------------

def _backfill_config():
    try:
        return load_config(ROOT).get("backfill", {})
    except ValueError:
        return {}


def run_daily_sync(argv=None):
    parser = argparse.ArgumentParser(description="每天 10:00：把缓存的 Strava 标题同步到佳明")
    parser.add_argument("--pending-root", default=str(ROOT), help="缓存文件所在目录，默认仓库根目录")
    parser.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR), help="日志目录")
    parser.add_argument("--max-items", type=int, default=0, help="最多处理条数，0 不限")
    parser.add_argument("--put-interval", type=float, default=1.0, help="两次佳明 PUT 之间的秒数")
    parser.add_argument("--dry-run", action="store_true", help="只读不写：不 PUT、不删缓存")
    args = parser.parse_args(argv)
    os.umask(0o077)
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"title-sync-{dt.datetime.now(LOCAL_TZ).strftime('%Y%m%d')}.log"
    backfill_cfg = _backfill_config()
    rate_retry_seconds = int(backfill_cfg.get("rate_retry_seconds", 1200))
    store = PendingStore(Path(args.pending_root) / PENDING_FILENAME)
    entries = store.load()
    if not entries:
        log("标题同步：缓存为空，无事可做", log_file)
        return 0
    log(f"标题同步：缓存 {len(entries)} 条", log_file)
    try:
        sys.path.insert(0, str(ROOT))
        from api_usage import UsageTracker
        tracker = UsageTracker()
        ok, reason = tracker.check_budget(bulk=True)
        if not ok:
            log(f"⏸️ Strava 配额不足，暂停本轮：{reason}", log_file)
            return 4
    except (OSError, ValueError) as error:
        log(f"⚠️ 用量守卫不可用，继续运行：{error}", log_file)
    # 国际区活动：pull.py 按缓存里最老的活动多拉 2 天（最少 2 天、最多 30 天）。
    oldest = None
    for entry in entries.values():
        start = strava_start({"start_date": entry.get("start_date"),
                              "start_date_local": entry.get("start_date_local")})
        if start is not None and (oldest is None or start < oldest):
            oldest = start
    days = 2
    if oldest is not None:
        days = max(2, min(30, (dt.datetime.now(LOCAL_TZ) - oldest).days + 2))
    try:
        com_records = fetch_com_records_via_pull(days)
        com = build_com_client(com_records)
    except (TitleSyncError, GarminError) as error:
        log(f"❌ 国际区客户端初始化失败：{error}", log_file)
        return 1
    try:
        cn = build_cn_client()
        cn.load_all_records(page_size=100, max_pages=2)
        log(f"国区客户端就绪，窗口内 {len(cn.records)} 条活动", log_file)
    except GarminError as error:
        cn = None
        log(f"⚠️ {error}；本轮只同步国际区，国区记为未配置", log_file)
    counts = {"renamed": 0, "skipped_equal": 0, "skipped_empty": 0, "no_match": 0, "failed": 0}
    processed = 0
    for strava_id in sorted(entries, key=lambda item: entries[item].get("queued_at", 0)):
        if args.max_items and processed >= args.max_items:
            break
        processed += 1
        entry = entries[strava_id]
        try:
            activity = fetch_strava_activity(strava_id)
        except StravaRateLimit:
            log(f"⏳ Strava 429，等待 {rate_retry_seconds} 秒后重试同一条", log_file)
            time.sleep(rate_retry_seconds)
            try:
                activity = fetch_strava_activity(strava_id)
            except StravaRateLimit:
                log("⏳ 再次 429，保存进度停本轮", log_file)
                return 4
        except Exception as error:
            attempts = store.mark_failed(strava_id, error)
            counts["failed"] += 1
            log(f"❌ Strava {strava_id} 读取失败（第 {attempts} 次）：{error}", log_file)
            continue
        if activity is None:
            log(f"🗑️ Strava {strava_id} 已删，清缓存", log_file)
            if not args.dry_run:
                store.remove(strava_id)
            continue
        if args.dry_run:
            log(f"[dry-run] Strava {strava_id} 标题 {activity.get('name')!r} → "
                f"{clean_title(activity.get('name', ''))!r}", log_file)
            continue
        outcome = sync_one(activity, com, cn, put_interval=args.put_interval)
        status = outcome["status"]
        counts[status if status in counts else "failed"] += 1
        log(f"Strava {strava_id} → {outcome['cleaned_title']!r}：{status} "
            f"（国际区 {outcome['com']} / 国区 {outcome['cn']}）", log_file)
        if status == "failed":
            attempts = store.mark_failed(strava_id, outcome["error"])
            if attempts >= 3:
                report_failure(FAILURE_QUEUE_PATH, FAILURE_JOB_ID, FAILURE_JOB_TITLE,
                               f"Strava {strava_id}：{outcome['error']}", attempt=attempts)
                store.remove(strava_id)
                log(f"❌ Strava {strava_id} 第 {attempts} 次失败，已写失败队列并清缓存", log_file)
        else:
            store.remove(strava_id)
    log(f"→ 本轮完成：改名 {counts['renamed']} 条，标题已一致 {counts['skipped_equal']} 条，"
        f"标题为空跳过 {counts['skipped_empty']} 条，两边都无对应 {counts['no_match']} 条，"
        f"失败 {counts['failed']} 条", log_file)
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(run_daily_sync())
