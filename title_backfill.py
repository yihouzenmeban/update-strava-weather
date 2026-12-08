#!/usr/bin/env python3
"""Strava 标题全量补扫到佳明（一次性）：与每日同步共用 sync_one。

从新到旧处理全部 Strava 活动；佳明标题已等于清洗后 Strava 标题的跳过不 PUT。
每处理一条就落盘进度（~/workspace/strava-title-sync/backfill-progress.json），
支持断点续跑。默认只跑第一批（100 条或 30 分钟），后续批次再跑；
--ids-file 可指定一个 Strava 活动 JSON 列表只处理这些（与分页二选一），
配合 --progress-file 给每个并行分片单独的进度文件。

Strava 限流照 backfill 的方案：真实 429（只认 HTTP 状态码）睡
rate_retry_seconds 重试同一条；连续 fast_failure_limit 次失败就保存进度退出。
佳明 PUT 之间隔 put_interval 秒，保守节流。
"""

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import title_sync
from title_sync import (
    DEFAULT_LOG_DIR, FAILURE_JOB_ID, FAILURE_JOB_TITLE, FAILURE_QUEUE_PATH,
    LOCAL_TZ, GarminError, StravaRateLimit, TitleSyncError, activity_id_str, clean_title, log,
    strava_read_strava, sync_one,
)


def _atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".backfill-progress.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class BackfillProgress:
    def __init__(self, path):
        self.path = Path(path)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            assert isinstance(data, dict)
        except (OSError, ValueError, AssertionError):
            data = {}
        self.data = {
            "started_at": data.get("started_at", dt.datetime.now(LOCAL_TZ).isoformat()),
            "counts": data.get("counts", {"processed": 0, "renamed": 0, "skipped_equal": 0,
                                          "skipped_empty": 0, "no_match": 0, "failed": 0}),
            "done_ids": data.get("done_ids", []),
            "failures": data.get("failures", {}),
            "renamed": data.get("renamed", {"com": {}, "cn": {}}),
        }
        self.done = set(str(item) for item in self.data["done_ids"])

    def save(self):
        self.data["done_ids"] = sorted(self.done, key=int)
        _atomic_write_json(self.path, self.data)

    def mark_done(self, strava_id, outcome):
        self.done.add(str(strava_id))
        counts = self.data["counts"]
        counts["processed"] += 1
        status = outcome["status"]
        if status == "renamed":
            counts["renamed"] += 1
        elif status == "skipped_equal":
            counts["skipped_equal"] += 1
        elif status == "skipped_empty":
            counts["skipped_empty"] += 1
        elif status == "no_match":
            counts["no_match"] += 1
        else:
            counts["failed"] += 1
            self.data["failures"][str(strava_id)] = outcome.get("error") or "failed"
        self.save()


def load_list_cache(path, client, refresh):
    """读磁盘缓存的佳明全量列表；没有或 --refresh-lists 时重新拉。"""
    path = Path(path)
    if not refresh and path.exists():
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(records, list) and records:
                client.records = records
                return records
        except (OSError, ValueError):
            pass
    records = client.load_all_records(page_size=100)
    _atomic_write_json(path, records)
    return records


def apply_renamed_to_cache(records, renamed_map):
    """续跑时把上一批已改的名字写进缓存列表，避免重复 PUT。"""
    for record in records:
        activity_id = str(record.get("activity_id", record.get("activityId")))
        if activity_id in renamed_map:
            if "name" in record:
                record["name"] = renamed_map[activity_id]
            if "activityName" in record:
                record["activityName"] = renamed_map[activity_id]
    return records


def run_backfill(argv=None):
    parser = argparse.ArgumentParser(description="Strava 标题全量补扫到佳明（一次性）")
    parser.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR), help="日志与进度目录")
    parser.add_argument("--max-items", type=int, default=100, help="本批最多处理条数")
    parser.add_argument("--max-minutes", type=float, default=30, help="本批最长分钟数")
    parser.add_argument("--put-interval", type=float, default=1.0, help="两次佳明 PUT 之间的秒数")
    parser.add_argument("--refresh-lists", action="store_true", help="重新拉佳明全量列表")
    parser.add_argument("--dry-run", action="store_true", help="只比对不 PUT、不写进度")
    parser.add_argument("--ids-file", default="",
                        help="只处理文件里的 Strava 活动（JSON 列表，含 id/name/start_date_local/distance/sport_type）；与分页二选一，用于并行分片")
    parser.add_argument("--progress-file", default="",
                        help="进度文件路径，默认 <log-dir>/backfill-progress.json；并行分片时每个 worker 用自己的文件")
    args = parser.parse_args(argv)
    os.umask(0o077)
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"backfill-{dt.datetime.now(LOCAL_TZ).strftime('%Y%m%d')}.log"
    started = time.time()
    deadline = started + args.max_minutes * 60
    backfill_cfg = title_sync._backfill_config()
    rate_retry_seconds = int(backfill_cfg.get("rate_retry_seconds", 1200))
    fast_failure_limit = int(backfill_cfg.get("fast_failure_limit", 3))
    progress_path = Path(args.progress_file) if args.progress_file else (log_dir / "backfill-progress.json")
    progress = BackfillProgress(progress_path)
    if args.dry_run:
        log("补扫 dry-run：只比对不 PUT、不写进度", log_file)

    try:
        sys.path.insert(0, str(title_sync.ROOT))
        from api_usage import UsageTracker
        ok, reason = UsageTracker().check_budget(bulk=True)
        if not ok:
            log(f"⏸️ Strava 配额不足，暂停本轮：{reason}", log_file)
            return 4
    except (OSError, ValueError) as error:
        log(f"⚠️ 用量守卫不可用，继续运行：{error}", log_file)

    try:
        com = title_sync.build_com_client()
        com_records = load_list_cache(log_dir / "com-activities.json", com, args.refresh_lists)
        apply_renamed_to_cache(com_records, progress.data["renamed"].get("com", {}))
        log(f"国际区全量列表 {len(com_records)} 条", log_file)
    except (TitleSyncError, GarminError) as error:
        log(f"❌ 国际区客户端初始化失败：{error}", log_file)
        return 1
    try:
        cn = title_sync.build_cn_client()
        cn_records = load_list_cache(log_dir / "cn-activities.json", cn, args.refresh_lists)
        apply_renamed_to_cache(cn_records, progress.data["renamed"].get("cn", {}))
        log(f"国区全量列表 {len(cn_records)} 条", log_file)
    except GarminError as error:
        cn = None
        log(f"⚠️ {error}；本轮只同步国际区，国区记为未配置", log_file)

    state = {"consecutive_failures": 0, "batch_processed": 0}
    listed_total = 0
    exhausted = False

    def process_activity(activity):
        """处理一条 Strava 活动。返回 True 继续、False 正常停本轮、"abort" 立即停并返回 4。"""
        if args.max_items and state["batch_processed"] >= args.max_items:
            return False
        if time.time() >= deadline:
            log(f"⏱️ 本批 {args.max_minutes} 分钟用完，保存进度停", log_file)
            return False
        strava_id = activity_id_str(activity)
        if not strava_id or strava_id in progress.done:
            return True
        state["batch_processed"] += 1
        outcome = sync_one(activity, com, cn, put_interval=args.put_interval,
                           dry_run=args.dry_run)
        status = outcome["status"]
        log(f"Strava {strava_id} {activity.get('start_date_local', '')[:10]} "
            f"{activity.get('sport_type', '')} {activity.get('name')!r} → "
            f"{outcome['cleaned_title']!r}：{status} "
            f"（国际区 {outcome['com']} / 国区 {outcome['cn']}）", log_file)
        if args.dry_run:
            return True
        if status == "failed":
            state["consecutive_failures"] += 1
            if "PUT 429" in (outcome.get("error") or ""):
                log("⏳ 佳明 PUT 429，等 60 秒再继续", log_file)
                time.sleep(60)
            if state["consecutive_failures"] >= fast_failure_limit:
                progress.mark_done(strava_id, outcome)
                log(f"❌ 连续 {fast_failure_limit} 次失败，保存进度停本轮", log_file)
                progress.save()
                return "abort"
        else:
            state["consecutive_failures"] = 0
            if status == "renamed":
                # 记下已改的佳明 id 与新名，续跑时先写进缓存列表防重复 PUT。
                for side in ("com", "cn"):
                    gid = outcome.get(f"{side}_id")
                    if gid and outcome.get(side) == "renamed":
                        progress.data["renamed"].setdefault(side, {})[gid] = outcome["cleaned_title"]
        progress.mark_done(strava_id, outcome)
        return True

    if args.ids_file:
        id_activities = json.loads(Path(args.ids_file).read_text(encoding="utf-8"))
        if not isinstance(id_activities, list):
            raise TitleSyncError("ids-file 内容必须是 JSON 列表")
        listed_total = len(id_activities)
        exhausted = True
        for activity in id_activities:
            result = process_activity(activity)
            if result == "abort":
                return 4
            if result is False:
                break
    else:
        page = 1
        stop_batch = False
        while True:
            if args.max_items and state["batch_processed"] >= args.max_items:
                break
            if time.time() >= deadline:
                log(f"⏱️ 本批 {args.max_minutes} 分钟用完，保存进度停", log_file)
                break
            try:
                batch = strava_read_strava("list", arguments=("200",), extra={
                    "STRAVA_PAGE": str(page), "STRAVA_AFTER": "0",
                    "STRAVA_BEFORE": str(int(time.time())),
                })
            except Exception as error:
                if "HTTP 429" in str(error):
                    log(f"⏳ Strava 429，等待 {rate_retry_seconds} 秒后重试同一页", log_file)
                    time.sleep(rate_retry_seconds)
                    try:
                        batch = strava_read_strava("list", arguments=("200",), extra={
                            "STRAVA_PAGE": str(page), "STRAVA_AFTER": "0",
                            "STRAVA_BEFORE": str(int(time.time())),
                        })
                    except Exception as retry_error:
                        if "HTTP 429" in str(retry_error):
                            log("⏳ 再次 429，保存进度停本轮", log_file)
                            return 4
                        raise
                else:
                    raise
            if not isinstance(batch, list):
                raise TitleSyncError("Strava 活动列表格式无效")
            listed_total += len(batch)
            for activity in batch:
                result = process_activity(activity)
                if result == "abort":
                    return 4
                if result is False:
                    stop_batch = True
                    break
            if stop_batch:
                break
            if len(batch) < 200:
                exhausted = True
                break
            page += 1

    counts = progress.data["counts"]
    elapsed_min = (time.time() - started) / 60
    rate = state["batch_processed"] / elapsed_min if elapsed_min > 0 else 0
    log(f"→ 本批处理 {state['batch_processed']} 条（{rate:.1f} 条/分钟），累计：改名 {counts['renamed']} 条，"
        f"标题已一致 {counts['skipped_equal']} 条，标题为空 {counts['skipped_empty']} 条，"
        f"两边都无对应 {counts['no_match']} 条，失败 {counts['failed']} 条；"
        f"{'Strava 列表已拉完' if exhausted else 'Strava 列表未拉完，下批继续'}", log_file)
    return 0


if __name__ == "__main__":
    sys.exit(run_backfill())
