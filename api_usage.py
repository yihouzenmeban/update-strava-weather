"""Track Strava API call volume against rate limits, reserving headroom for webhook.

Every data-API call is logged with timestamp + method. Two counters are kept:
- daily counters, reset at Beijing 08:00 (UTC midnight)
- 15-minute sliding window

Counting model (verified 2026-10-21 against live response headers): Strava
increments BOTH its read and overall counters for every data-API call,
whatever the method — x-readratelimit-usage always equals x-ratelimit-usage,
and once the read window is exhausted even PUT requests are rejected with
429. The overall limits (400/15min, 4000/day) are therefore unreachable —
the read limits (200/15min, 2000/day) always bind first — so only the read
counters are tracked here.

Bulk operations (backfill, batch mute, ...) must pass check_budget() before
starting and during processing; the webhook path (--activity-id) is exempt.
"""

import datetime as dt
import fcntl
import json
import math
import os
import stat
import sys
import tempfile
import weakref
from pathlib import Path

ROOT = Path(__file__).resolve().parent
USAGE_FILE = ROOT / ".strava_api_usage.json"
WINDOW_SECONDS = 900


class _RecentWrite:
    """Keep one descriptor alive while readers check the last atomic write."""

    def __init__(self, fd):
        self.fd = os.dup(fd)
        weakref.finalize(self, os.close, self.fd)


class UsageTracker:
    # The request logger and the budget guard can be different instances.
    _recent = None

    def __init__(self, path=None, config=None, now_fn=None):
        self.path = Path(path) if path is not None else USAGE_FILE
        self.config = config or self._load_config()
        self._now = now_fn

    def _load_config(self):
        sys.path.insert(0, str(ROOT))
        from project_config import load_config
        return load_config(ROOT)["rate_limit"]

    def _now_ts(self):
        import time
        return self._now() if self._now else time.time()

    def _utc_date(self, ts):
        # Strava 配额按 UTC 午夜重置（= 北京时间 08:00）
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()

    def _empty(self, today):
        return {"daily_date": today, "read_daily": 0, "window": []}

    def _read_locked(self):
        recent = UsageTracker._recent
        if recent is not None:
            try:
                info = self.path.stat()
                if (info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600
                        and os.path.samestat(info, os.fstat(recent.fd))):
                    # Read fresh bytes without sharing a file offset across forks.
                    raw = os.pread(recent.fd, info.st_size + 1, 0)
                    if len(raw) == info.st_size:
                        return json.loads(raw.decode("utf-8"))
            except OSError:
                pass
        with self.path.open(encoding="utf-8") as f:
            return json.load(f)

    def _load(self, now):
        today = self._utc_date(now)
        try:
            fd = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError:
            return self._empty(today), None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise OSError("unsafe usage lock")
            os.fchmod(fd, 0o600)
            # Lock a stable inode: replacing the JSON must not replace the lock.
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                data = self._read_locked()
            except (ValueError, OSError):
                data = None
            if not isinstance(data, dict) or data.get("daily_date") != today:
                data = self._empty(today)
            data.pop("overall_daily", None)  # 旧记量文件的 overall 计数已废弃
            # prune 15-min window; 条目为时间戳，兼容旧格式 [ts, is_read]
            cutoff = now - WINDOW_SECONDS
            window = data.get("window")
            recent = []
            if isinstance(window, list):
                for entry in window:
                    stamp = entry[0] if isinstance(entry, list) and entry else entry
                    if type(stamp) in (int, float) and cutoff < stamp < math.inf:
                        recent.append(stamp)
            data["window"] = recent
            if type(data.get("read_daily")) is not int or data["read_daily"] < 0:
                data["read_daily"] = len(recent)
            return data, fd
        except OSError:
            os.close(fd)
            return self._empty(today), None
        except BaseException:
            os.close(fd)
            raise

    def _save(self, data, fd):
        if fd is None:
            return
        try:
            # atomic replace through temp file
            tmp_fd, tmp_path = tempfile.mkstemp(prefix=".strava_api_usage.", dir=self.path.parent)
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as out:
                    out.write(json.dumps(data))
                    out.flush()
                    os.fsync(out.fileno())
                    try:
                        recent = _RecentWrite(out.fileno())
                    except OSError:
                        recent = None
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.path)
                UsageTracker._recent = recent
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def log_call(self, method, endpoint=""):
        now = self._now_ts()
        # 每个调用都计入 read（见模块 docstring 的实测结论），不再区分方法
        data, fd = self._load(now)
        try:
            data["window"].append(now)
            data["read_daily"] += 1
        finally:
            self._save(data, fd)

    def get_status(self):
        now = self._now_ts()
        data, fd = self._load(now)
        try:
            cfg = self.config
            return {
                "read_15min_used": len(data["window"]), "read_15min_limit": cfg["read_15min"],
                "read_15min_reserve": cfg["reserve_read_15min"],
                "read_daily_used": data["read_daily"], "read_daily_limit": cfg["read_daily"],
                "read_daily_reserve": cfg["reserve_read_daily"],
            }
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def check_budget(self, bulk=True):
        """Bulk operations must stay out of the webhook reserve.

        Returns (ok, reason). The webhook path (bulk=False) is never blocked.
        """
        if not bulk:
            return True, ""
        s = self.get_status()
        checks = [
            ("read_15min", "15分钟读取"),
            ("read_daily", "每日读取"),
        ]
        for key, label in checks:
            if s[f"{key}_used"] >= s[f"{key}_limit"] - s[f"{key}_reserve"]:
                return False, (f"{label}已用 {s[f'{key}_used']}/{s[f'{key}_limit']}，"
                               f"触及 webhook 预留额度（{s[f'{key}_reserve']}），批量操作暂停")
        return True, ""


def format_status(status):
    def line(label, key):
        used, limit, reserve = status[f"{key}_used"], status[f"{key}_limit"], status[f"{key}_reserve"]
        avail = max(0, limit - reserve - used)
        return f"{label}: {used}/{limit}（预留 {reserve}，可用 {avail}）"
    return "\n".join([
        line("read    15分钟", "read_15min"),
        line("read    今天  ", "read_daily"),
    ])


def main(argv):
    if len(argv) < 2:
        print("用法: api_usage.py log <METHOD> <PATH> | status | check", file=sys.stderr)
        return 2
    tracker = UsageTracker()
    command = argv[1]
    if command == "log":
        if len(argv) != 4:
            print("用法: api_usage.py log <METHOD> <PATH>", file=sys.stderr)
            return 2
        tracker.log_call(argv[2], argv[3])
        return 0
    if command == "status":
        print(format_status(tracker.get_status()))
        return 0
    if command == "check":
        ok, reason = tracker.check_budget(bulk=True)
        if not ok:
            print(f"⏸️ {reason}", file=sys.stderr)
        return 0 if ok else 1
    print(f"未知命令: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
