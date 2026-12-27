"""Strava data requests shared by sync, title lookup and the read-only CLI."""

from collections import ChainMap
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from project_config import load_config, read_json


ROOT = Path(__file__).resolve().parent


class SyncError(Exception):
    pass


class StopBatchError(SyncError):
    pass


def check_config(config):
    for field in ("client_id", "client_secret"):
        value = config["strava"][field]
        if not value or "在这里粘贴" in value:
            raise ValueError(f"请在 config.local.json 的 strava.{field} 中填好 {field.upper()}")


def access_token(config, interactive, *, report_to=None):
    # Reopen on every request so rotations during a long batch are visible.
    path = ROOT / ".strava_tokens.json"
    tokens = read_json(path, private=True)
    if not isinstance(tokens, dict):
        raise StopBatchError("令牌缓存无效，请运行 ./update_strava_weather.sh login 完成授权")
    expires = str(tokens.get("expires_at", 0))
    if not re.fullmatch(r"[0-9]+", expires):
        raise StopBatchError("令牌缓存无效，请运行 ./update_strava_weather.sh login 完成授权")
    if (not tokens.get("access_token") or not tokens.get("refresh_token")
            or time.time() >= int(expires) - config["strava"]["token_refresh_margin_seconds"]):
        # Keep refresh, atomic persistence and interactive login in the shell.
        env = os.environ.copy()
        if not interactive:
            env["STRAVA_NONINTERACTIVE"] = "1"
        result = subprocess.run(["bash", str(ROOT / "update_strava_weather.sh"), "_ensure_token"],
                                env=env, stdout=report_to or sys.stderr)
        if result.returncode:
            raise StopBatchError("请先运行 ./update_strava_weather.sh login 完成授权，再重试")
        tokens = read_json(path, private=True)
    elif report_to is not None:
        print("→ 令牌仍有效，跳过刷新", file=report_to)
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
        raise StopBatchError("令牌缓存无效，请运行 ./update_strava_weather.sh login 完成授权")
    return token


def usage_tracker(config, root=ROOT):
    try:
        from api_usage import UsageTracker
        return UsageTracker(path=root / ".strava_api_usage.json", config=config["rate_limit"])
    except (ImportError, OSError, ValueError):
        return None


def check_api_status(code):
    if re.fullmatch(r"2[0-9][0-9]", code):
        return
    if code in ("401", "403"):
        raise StopBatchError(f"Strava API HTTP {code}：请运行 ./update_strava_weather.sh login "
                             "重新授权，确保授予 activity:read_all,activity:write")
    if code == "429":
        raise StopBatchError("Strava API HTTP 429：请求次数达到限制，请稍后重试")
    if code == "404":
        raise SyncError("Strava API HTTP 404：活动或轨迹不存在，或当前账号没有访问权限")
    raise SyncError(f"Strava API HTTP {code}：请求失败")


def request(config, method, endpoint, *, body=None, allow_missing=False, interactive=False, report_status=False):
    check_config(config)
    token = access_token(config, interactive, report_to=sys.stderr if interactive else None)
    http = config["http"]
    base = config["strava"]["api_base_url"].rstrip("/")
    workdir = tempfile.TemporaryDirectory(prefix="strava-request-") if body is not None else nullcontext()
    with workdir as directory:
        command = ["curl", "-q", "-sS", "--connect-timeout", str(http["connect_timeout_seconds"]),
                   "--max-time", str(http["request_timeout_seconds"]), "--header", "@-",
                   "-X", method, "-w", r"\n%{http_code}", f"{base}/{endpoint}"]
        if body is not None:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as output:
                output.write(json.dumps(body, ensure_ascii=False))
            command.extend(["-H", "Content-Type: application/json; charset=utf-8",
                            "--data-binary", f"@{output.name}"])
        result = subprocess.run(command, input=f"Authorization: Bearer {token}\n".encode(), capture_output=True)
        tracker = usage_tracker(config)
        if tracker is not None:
            try:
                tracker.log_call(method, "/" + endpoint)
            except (OSError, ValueError, TypeError, IndexError):
                # A bookkeeping failure must not cause a successful PUT to be retried.
                pass
        if result.returncode:
            raise SyncError("Strava API 网络请求失败")
        # Check curl's trailer before decoding the body. Never echo malformed output.
        if not re.fullmatch(rb"\n[0-9]{3}", result.stdout[-4:]):
            raise SyncError("Strava API 未返回有效的 HTTP 状态码")
        code = result.stdout[-3:].decode("ascii")
        if code == "404" and allow_missing:
            return {}
        check_api_status(code)
        try:
            text = str(memoryview(result.stdout)[:-4], "utf-8")
            del result  # Release the raw track before allocating the decoded points.
            payload = json.loads(text)
        except ValueError:
            raise SyncError("Strava API 返回了无效的 JSON 响应") from None
        if report_status:
            print(f"→ HTTP 状态码: {code}")
        return payload


def activity_endpoint(activity_id):
    if not re.fullmatch(r"[1-9][0-9]*", str(activity_id)):
        raise SyncError("请通过环境变量 ACTIVITY_ID 指定有效的活动 ID（正整数）")
    return f"activities/{activity_id}"


def read_strava(command, activity_id=None, allow_missing=False, extra=None, arguments=(), *, interactive=False):
    config = load_config(ROOT)
    options = ChainMap(extra, os.environ) if extra else os.environ
    if command == "list":
        count = str((arguments and arguments[0]) or config["strava"]["list_count"])
        if not re.fullmatch(r"[1-9][0-9]{0,2}", count) or int(count) > 200:
            raise SyncError("活动数量必须为 1–200 的整数")
        page = options.get("STRAVA_PAGE") or "1"
        if not re.fullmatch(r"[1-9][0-9]{0,8}", page):
            raise SyncError("STRAVA_PAGE 必须为正整数")
        endpoint = f"athlete/activities?page={page}&per_page={count}"
        for key in ("after", "before"):
            name = f"STRAVA_{key.upper()}"
            value = options.get(name)
            if value:
                if not re.fullmatch(r"[0-9]{1,12}", value):
                    raise SyncError(f"{name} 必须为非负整数时间戳")
                endpoint += f"&{key}={value}"
    elif command in ("get", "streams"):
        endpoint = activity_endpoint(activity_id)
        if command == "streams":
            keys = options.get("STRAVA_STREAM_KEYS") or "latlng,altitude,time"
            if keys not in ("latlng", "latlng,altitude,time"):
                raise SyncError("STRAVA_STREAM_KEYS 无效")
            endpoint += f"/streams?keys={keys}&key_by_type=true"
    else:
        raise SyncError("无效的 Strava 读取命令")
    return request(config, "GET", endpoint, allow_missing=allow_missing, interactive=interactive)


def put_activity(activity_id, updates):
    return request(load_config(ROOT), "PUT", activity_endpoint(activity_id), body=updates, report_status=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        data = read_strava(sys.argv[1], os.environ.get("ACTIVITY_ID"), arguments=sys.argv[2:], interactive=True)
        print(json.dumps(data, ensure_ascii=False))
    except (SyncError, OSError, ValueError) as error:
        print(f"❌ {error}", file=sys.stderr)
        sys.exit(1)
