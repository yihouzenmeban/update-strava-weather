#!/usr/bin/env python3
"""Calculate changed activity fields and prepare the manual update preview."""

import json
import os
from pathlib import Path
import re
import sys

from peaks import update_peak_line
from project_config import load_config
from strava_api import SyncError, activity_id_str, check_config, put_activity, read_strava
from weather_template import load_template, render_title, strip_weather, translate_trailrun_title


class IndoorActivity(ValueError):
    pass


def build_updates(activity, *, template, title_config, emoji="", description="", peak_line="",
                  reorder_enabled=True, reorder_only=False, map_style="", commute_fix=False,
                  visibility_fix=False, force=False):
    sport_type = activity.get("sport_type") or ""
    trainer = bool(activity.get("trainer"))
    if (trainer or sport_type.startswith("Virtual")) and not force:
        raise IndoorActivity(f"跳过跑步机/室内活动（sport_type={sport_type}, trainer={trainer}），不更新天气")

    name, desc = activity.get("name") or "", activity.get("description") or ""
    new_name = name
    if reorder_only:
        new_desc = desc
    else:
        new_name = render_title(name, emoji.strip(), title_config)
        desc_clean, block = strip_weather(desc, template), description.strip()
        new_desc = (desc_clean + "\n" + block if desc_clean else block) if block else desc_clean
    # 越野跑「越野跑（时段）」格式标题译成英文是个人特性，
    # title.translate_trail_run 打开才生效；天气已写好只攒改动时同样生效。
    if title_config.get("translate_trail_run"):
        new_name = translate_trailrun_title(new_name, sport_type)
    if reorder_enabled:
        new_desc = update_peak_line(new_desc, peak_line.strip(), template)
    # 同步写出的描述不留末尾空行：gearaut 天气块自带一个结尾换行，
    # 原样回传会在 Strava 里多出一行空白；只清末尾换行，不动内容。
    new_desc = new_desc.rstrip("\r\n")

    updates = {key: value for key, value, previous in (
        ("name", new_name, name), ("description", new_desc, desc)) if value != previous}
    if commute_fix:
        updates.update(commute=True, hide_from_home=True)
    if visibility_fix:
        # 可见性只往更私密改：通勤骑行且尚未「只有你」时随本次 PUT 改为 only_me。
        updates["visibility"] = "only_me"
    map_style = map_style.strip()
    if map_style and (updates or reorder_only):
        # Map style cannot be read back; attach it to an existing write or an explicit ancillary update.
        if not re.fullmatch(r"[a-z0-9_]+", map_style):
            raise ValueError("MAP_STYLE 格式无效")
        updates["selected_polyline_style"] = map_style
    return updates


def print_preview(activity, updates):
    name, desc = activity.get("name") or "", activity.get("description") or ""
    print("  原标题:", name)
    print("  新标题:", updates.get("name", name))
    if desc:
        print("  原描述:", desc.replace("\n", " | "))
    print("  新描述:")
    print(updates.get("description", desc))


def _env_or_file(value_key, file_key):
    path = os.environ.get(file_key, "")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8")
    return os.environ.get(value_key, "")


def manual_update(dry_run=False):
    activity_id = os.environ.get("ACTIVITY_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", activity_id):
        print("❌ 请通过环境变量 ACTIVITY_ID 指定有效的活动 ID（正整数）", file=sys.stderr)
        return 1
    reorder_only = os.environ.get("STRAVA_REORDER_ONLY") == "1"
    try:
        config = load_config()
        check_config(config)
        template = load_template(config=config["weather"])
        snapshot = os.environ.get("STRAVA_SYNC_ACTIVITY_FILE", "")
        if snapshot:
            try:
                activity = json.loads(Path(snapshot).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                print("❌ 无法读取有效活动数据", file=sys.stderr)
                return 1
        else:
            print(f"→ 拉取活动 {activity_id} 当前内容...")
            activity = read_strava("get", activity_id, interactive=True, config=config)
        if not isinstance(activity, dict) or activity_id_str(activity) != activity_id:
            print("❌ 活动 ID 与目标不一致或数据无效", file=sys.stderr)
            return 1
        updates = build_updates(
            activity, template=template, title_config=config["title"],
            emoji=_env_or_file("WEATHER_EMOJI", "WEATHER_EMOJI_FILE"),
            description=_env_or_file("WEATHER_DESC", "WEATHER_DESC_FILE"),
            peak_line=os.environ.get("PEAK_LINE", ""),
            reorder_enabled=config["weather"]["reorder_summitbag"],
            reorder_only=reorder_only, map_style=os.environ.get("MAP_STYLE", ""),
            commute_fix=os.environ.get("STRAVA_COMMUTE_FIX") == "1",
            visibility_fix=os.environ.get("STRAVA_VISIBILITY_FIX") == "1",
            force=os.environ.get("FORCE") == "1")
    except IndoorActivity as error:
        print(f"⏭️ {error}\n   如需清理已误标的旧天气标注，请加 FORCE=1")
        return 2
    except (SyncError, OSError, ValueError) as error:
        print(f"❌ {error}", file=sys.stderr)
        return 1
    if not updates:
        print("⏭️ 没有需要提交的变化，不更新")
        return 3 if reorder_only else 0
    print_preview(activity, updates)
    if dry_run or os.environ.get("DRY_RUN") == "1":
        print("→ DRY_RUN=1，仅预览不更新")
        return 0
    if os.environ.get("YES") != "1":
        print()
        try:
            answer = input("→ 确认覆盖此活动？[y/N] ")
        except EOFError:
            answer = ""
        if not re.fullmatch(r"[Yy]", answer.strip()):
            print("❌ 已取消，未更新", file=sys.stderr)
            return 1
    print(f"→ 正在更新活动 {activity_id} ...")
    try:
        response = put_activity(activity_id, updates, interactive=True, config=config)
    except (SyncError, OSError, ValueError) as error:
        print(f"❌ {error}", file=sys.stderr)
        return 1
    if activity_id_str(response) == activity_id:
        print("✅ 更新成功")
        print("  name       :", response.get("name"))
        print("  description:", response.get("description"))
        return 0
    print("❌ 失败:", json.dumps(response, ensure_ascii=False, indent=2), file=sys.stderr)
    return 1


if __name__ == "__main__":
    os.umask(0o077)
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    sys.exit(manual_update(dry_run=(mode == "show")))
