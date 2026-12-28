"""Strava data requests shared by sync, title lookup and the read-only CLI."""

from collections import ChainMap
from contextlib import nullcontext, redirect_stdout
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

from project_config import atomic_write_json, load_config, read_json


ROOT = Path(__file__).resolve().parent


class SyncError(Exception):
    pass


class StopBatchError(SyncError):
    pass


class TokenError(StopBatchError):
    """A credential failure affects every request, including optional streams."""


def check_config(config):
    for field in ("client_id", "client_secret"):
        value = config["strava"][field]
        if not value or "在这里粘贴" in value:
            raise ValueError(f"请在 config.local.json 的 strava.{field} 中填好 {field.upper()}")


def activity_id_str(activity):
    """活动 ID 的规范字符串形式：优先使用 Strava 提供的 id_str，缺失时回落到 str(id)。"""
    if not isinstance(activity, dict):
        return ""
    return activity.get("id_str") or str(activity.get("id", ""))


def save_tokens(new_tokens, path=None):
    path = Path(path) if path is not None else ROOT / ".strava_tokens.json"
    data = read_json(path, private=True)
    if not isinstance(data, dict):
        data = {}
    data.update({key: new_tokens[key] for key in ("access_token", "refresh_token", "expires_at", "scope")
                 if key in new_tokens})
    atomic_write_json(path, data, prefix=".strava_tokens.")


def oauth_token_request(config, grant_type, value):
    http = config["http"]
    base = config["strava"]["api_base_url"].rstrip("/")
    field = "code" if grant_type == "authorization_code" else "refresh_token"
    form = urlencode({
        "client_id": config["strava"]["client_id"],
        "client_secret": config["strava"]["client_secret"],
        "grant_type": grant_type,
        field: value,
    }).encode("utf-8")
    result = subprocess.run(
        ["curl", "-q", "-sS", "--connect-timeout", str(http["connect_timeout_seconds"]),
         "--max-time", str(http["request_timeout_seconds"]), "-X", "POST",
         f"{base}/oauth/token", "--data-binary", "@-", "-w", r"\n%{http_code}"],
        input=form, capture_output=True)
    if result.returncode:
        raise TokenError("Strava OAuth 网络请求失败，请稍后重试")
    if not re.fullmatch(rb"\n[0-9]{3}", result.stdout[-4:]):
        raise TokenError("Strava OAuth 未返回有效的 HTTP 状态码，请稍后重试")
    status = result.stdout[-3:].decode("ascii")
    if status in ("400", "401", "403"):
        return None
    if not status.startswith("2"):
        raise TokenError(f"Strava OAuth 服务异常（状态码 {status}），请稍后重试")
    try:
        payload = json.loads(result.stdout[:-4].decode("utf-8"))
    except ValueError:
        raise TokenError("Strava OAuth 返回了无效的 JSON 响应，请稍后重试") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("athlete", {}), dict):
        raise TokenError("Strava OAuth 返回格式无效，请稍后重试")
    for key in ("access_token", "refresh_token"):
        token = payload.get(key)
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise TokenError("Strava OAuth 返回的令牌无效，请稍后重试")
    expires = payload.get("expires_at")
    if type(expires) is not int or expires <= time.time():
        raise TokenError("Strava OAuth 返回的过期时间无效，请稍后重试")
    try:
        time.localtime(expires)
    except (OSError, OverflowError, ValueError):
        raise TokenError("Strava OAuth 返回的过期时间无效，请稍后重试") from None
    return payload


def exchange_auth_code(config, code):
    print("→ 用授权码换取令牌...")
    payload = oauth_token_request(config, "authorization_code", code)
    if payload is None:
        raise SyncError("换取失败，请检查授权码及应用配置")
    save_tokens(payload)
    print("✅ 换取成功")
    print("  athlete id:", payload.get("athlete", {}).get("id"))
    print("  scope     :", payload.get("scope", ""))
    print("  过期时间  :", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(payload["expires_at"])))
    print(f"→ 令牌已保存到 {ROOT / '.strava_tokens.json'}")


def do_login(config):
    from strava_oauth import authorize
    try:
        code = authorize(config["strava"]["client_id"], timeout=config["strava"]["oauth_timeout_seconds"])
    except (OSError, RuntimeError, ValueError) as error:
        raise SyncError(f"Strava 授权未完成：{error}") from None
    if not code:
        raise SyncError("未收到授权码")
    exchange_auth_code(config, code)


def access_token(config, interactive, *, report_to=None):
    # Reopen on every request so rotations during a long batch are visible.
    path = ROOT / ".strava_tokens.json"
    tokens = read_json(path, private=True)
    if not isinstance(tokens, dict):
        raise TokenError("令牌缓存无效，请运行 ./update_strava_weather.sh login 完成授权")
    expires = str(tokens.get("expires_at", 0))
    if not re.fullmatch(r"[0-9]+", expires):
        raise TokenError("令牌缓存无效，请运行 ./update_strava_weather.sh login 完成授权")
    out = report_to or sys.stderr
    margin = config["strava"]["token_refresh_margin_seconds"]
    if not tokens.get("access_token") or not tokens.get("refresh_token") or time.time() >= int(expires) - margin:
        refresh = tokens.get("refresh_token")
        payload = None
        if refresh:
            print("→ 令牌已过期，刷新中...", file=out)
            payload = oauth_token_request(config, "refresh_token", refresh)
        if payload is not None:
            save_tokens(payload, path)
            print("✅ 已刷新", file=out)
        elif not interactive or os.environ.get("STRAVA_NONINTERACTIVE") == "1":
            raise TokenError("请先运行 ./update_strava_weather.sh login 完成授权，再重试")
        else:
            with redirect_stdout(out):
                do_login(config)
        tokens = read_json(path, private=True)
    elif report_to is not None:
        print("→ 令牌仍有效，跳过刷新", file=report_to)
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
        raise TokenError("令牌缓存无效，请运行 ./update_strava_weather.sh login 完成授权")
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
    try:
        token = access_token(config, interactive, report_to=sys.stderr if interactive else None)
    except (OSError, ValueError) as error:
        raise TokenError(f"无法获取 Strava 令牌，请检查本地配置和文件权限：{error}") from None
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


def read_strava(command, activity_id=None, allow_missing=False, extra=None, arguments=(), *,
                interactive=False, config=None):
    if config is None:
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


def put_activity(activity_id, updates, *, interactive=False, config=None):
    if config is None:
        config = load_config(ROOT)
    return request(config, "PUT", activity_endpoint(activity_id),
                   body=updates, interactive=interactive, report_status=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        command = sys.argv[1] if len(sys.argv) > 1 else ""
        if command in ("login", "auth"):
            config = load_config(ROOT)
            check_config(config)
            # Check the destination before opening the browser or consuming a one-time code.
            read_json(ROOT / ".strava_tokens.json", private=True)
        if command == "login":
            do_login(config)
        elif command == "auth":
            if len(sys.argv) > 2:
                raise SyncError("用法: ./update_strava_weather.sh auth（从标准输入读取授权码，不接受命令行参数）")
            if sys.stdin.isatty():
                code = getpass.getpass("→ 粘贴授权码: ")
            else:
                code = sys.stdin.readline().rstrip("\r\n")
            if not code:
                raise SyncError("用法: ./update_strava_weather.sh auth（从标准输入读取授权码）")
            exchange_auth_code(config, code)
        else:
            data = read_strava(command, os.environ.get("ACTIVITY_ID"), arguments=sys.argv[2:], interactive=True)
            print(json.dumps(data, ensure_ascii=False))
    except (SyncError, OSError, ValueError) as error:
        print(f"❌ {error}", file=sys.stderr)
        sys.exit(1)
