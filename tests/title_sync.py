#!/usr/bin/env python3
"""Exercise Strava title -> Garmin title sync with no external API calls."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import title_sync
import title_backfill


class FakeGarminClient:
    """In-memory Garmin client: normalized records + rename log."""

    def __init__(self, records):
        self.records = [dict(r) for r in records]
        self.renames = []  # (activity_id, new_name)
        self.fail_rename_ids = set()

    def find(self, start, distance_m, garmin_type):
        return title_sync.match_garmin_activity(
            {"start": start, "distance_m": distance_m, "garmin_type": garmin_type},
            self.records)

    def current_name(self, activity_id):
        for record in self.records:
            if str(record.get("activity_id") or record.get("activityId")) == str(activity_id):
                return record.get("name") or record.get("activityName")
        return None

    def rename(self, activity_id, new_name):
        if str(activity_id) in self.fail_rename_ids:
            raise title_sync.GarminError(f"rename failed for {activity_id}")
        self.renames.append((str(activity_id), new_name))
        for record in self.records:
            if str(record.get("activity_id") or record.get("activityId")) == str(activity_id):
                if "name" in record:
                    record["name"] = new_name
                if "activityName" in record:
                    record["activityName"] = new_name
        return True


def strava_activity(activity_id=1, name="晨跑 🌞", start="2026-12-02T13:55:27Z",
                    distance=10033.0, sport_type="Ride"):
    # start_date 是真 UTC；start_date_local 是本地墙钟（Strava 会在后面补一个 Z）。
    import datetime as dt
    utc = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    local = utc.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return {"id": activity_id, "name": name, "start_date": start,
            "start_date_local": local.strftime("%Y-%m-%dT%H:%M:%SZ"), "distance": distance,
            "sport_type": sport_type}


def garmin_record(activity_id=101, name="朝阳区 骑行", start_local="2026-12-02 21:55:27",
                  distance_km=10.03, type_key="cycling"):
    return {"activity_id": activity_id, "name": name, "type": type_key,
            "start_local": start_local, "distance_km": distance_km}


class CleanTitleTest(unittest.TestCase):
    def test_removes_each_strip_emoji(self):
        for emoji in title_sync.TITLE_STRIP_EMOJIS:
            self.assertEqual(title_sync.clean_title(f"晨跑 {emoji}"), "晨跑")

    def test_removes_combined_weather_and_cold(self):
        self.assertEqual(title_sync.clean_title("Morning Trail Run 🌞🥶"),
                         "Morning Trail Run")
        self.assertEqual(title_sync.clean_title("晚间骑行 🌙"), "晚间骑行")
        self.assertEqual(title_sync.clean_title("晨间骑行 🌥️"), "晨间骑行")
        self.assertEqual(title_sync.clean_title("跑步 🌧️💨"), "跑步")

    def test_keeps_other_emoji_and_text(self):
        self.assertEqual(title_sync.clean_title("跑步 🏃"), "跑步 🏃")
        self.assertEqual(title_sync.clean_title("测试 🍚"), "测试 🍚")
        self.assertEqual(title_sync.clean_title("越野跑（上午）"), "越野跑（上午）")

    def test_collapses_whitespace_and_empty(self):
        self.assertEqual(title_sync.clean_title("跑步  🌧️  "), "跑步")
        self.assertEqual(title_sync.clean_title("🌞🥶"), "")
        self.assertEqual(title_sync.clean_title("晨跑 🌞 5km"), "晨跑 5km")

    def test_variant_selector_after_emoji_is_removed_too(self):
        # Strava 标题常写作 🥵️（U+1F975 + U+FE0F）；只去 emoji 本体会残留看不见的 ️。
        self.assertEqual(title_sync.clean_title("香山五攀 🌞🥵️"), "香山五攀")
        self.assertEqual(title_sync.clean_title("跑步🥵️ 5km"), "跑步 5km")
        self.assertEqual(title_sync.clean_title("🥵️"), "")


class MatchTest(unittest.TestCase):
    def test_exact_match_real_ride(self):
        # 实测：Strava 21202704503 与佳明 25268589071，开始时间分秒不差，距离差 3 米。
        activity = strava_activity()
        record = garmin_record()
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": title_sync.strava_garmin_type(activity["sport_type"])},
            [record])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activity_id"], 101)

    def test_start_ten_minutes_apart_still_matches(self):
        # 放宽后：开始差 10 分钟、距离对得上，仍是同一趟。
        activity = strava_activity()
        record = garmin_record(start_local="2026-12-02 22:05:27")  # 10 分钟后
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [record])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activity_id"], 101)

    def test_distance_800m_apart_still_matches(self):
        # 放宽后：距离差 797 米、开始时间对得上，仍是同一趟。
        activity = strava_activity()
        record = garmin_record(distance_km=10.83)  # 差 797 米
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [record])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activity_id"], 101)

    def test_same_day_two_activities_picks_closest(self):
        # 同一天两条活动都在放宽窗口内：开始时间更近的那条赢。
        activity = strava_activity()
        later = garmin_record(activity_id=101, start_local="2026-12-02 22:05:27",
                              distance_km=10.03, type_key="cycling")
        nearer = garmin_record(activity_id=102, start_local="2026-12-02 21:55:27",
                               distance_km=10.83, type_key="cycling")
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [later, nearer])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activity_id"], 102)

    def test_start_and_distance_both_outside_windows(self):
        # 开始差 31 分钟、距离差 1167 米：两项都超标，不匹配。
        activity = strava_activity()
        record = garmin_record(start_local="2026-12-02 22:26:27",
                               distance_km=11.2)
        self.assertIsNone(title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [record]))

    def test_different_day_no_match(self):
        # 同一时刻、同一距离，但不是同一天：不匹配。
        activity = strava_activity()
        record = garmin_record(start_local="2026-12-03 21:55:27")
        self.assertIsNone(title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [record]))

    def test_type_mismatch_still_matches(self):
        # 类型不再是匹配条件：Strava TrailRun 对佳明 hiking，开始时间与距离
        # 都对得上（实测 283 条 no_match 都是这种情况，两边分类口径不同）。
        activity = strava_activity(sport_type="TrailRun")
        record = garmin_record(type_key="hiking")
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": title_sync.strava_garmin_type(activity["sport_type"])},
            [record])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activity_id"], 101)

    def test_type_match_preferred_over_mismatch(self):
        # 两个候选开始时间与距离都一样，类型一致的优先。
        activity = strava_activity()
        matching = garmin_record(activity_id=101, type_key="cycling")
        other = garmin_record(activity_id=102, type_key="running")
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [other, matching])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activity_id"], 101)

    def test_type_mismatch_tie_is_ambiguous(self):
        # 两个候选开始时间与距离都一样、类型都不一致，无法区分。
        activity = strava_activity()
        first = garmin_record(activity_id=101, type_key="running")
        second = garmin_record(activity_id=102, type_key="hiking")
        self.assertIsNone(title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [first, second]))

    def test_ambiguous_two_candidates(self):
        activity = strava_activity()
        first = garmin_record(activity_id=101)
        second = garmin_record(activity_id=102)  # 同一秒、同一距离
        self.assertIsNone(title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [first, second]))

    def test_connectapi_list_record_shape(self):
        activity = strava_activity()
        record = {"activityId": 202, "activityName": "朝阳区 骑行",
                  "activityType": {"typeKey": "cycling"},
                  "startTimeLocal": "2026-12-02 21:55:27", "distance": 10030.0}
        matched = title_sync.match_garmin_activity(
            {"start": title_sync.strava_start(activity),
             "distance_m": activity["distance"],
             "garmin_type": "cycling"}, [record])
        self.assertIsNotNone(matched)
        self.assertEqual(matched["activityId"], 202)

    def test_unknown_sport_type_has_no_match(self):
        self.assertIsNone(title_sync.strava_garmin_type("AlpineSki"))


class ActivityIdStrTest(unittest.TestCase):
    def test_prefers_id_str_when_present(self):
        self.assertEqual(title_sync.activity_id_str(
            {"id": 25295921179, "id_str": "25295921179"}), "25295921179")

    def test_falls_back_to_numeric_id(self):
        self.assertEqual(title_sync.activity_id_str({"id": 25295921179}), "25295921179")

    def test_large_id_beyond_53_bits_stays_exact_via_id_str(self):
        big = 2 ** 63 - 1
        self.assertEqual(title_sync.activity_id_str({"id": big, "id_str": str(big)}), str(big))

    def test_record_keys_huge_id_by_id_str(self):
        with tempfile.TemporaryDirectory() as directory:
            store = title_sync.PendingStore(Path(directory) / "pending.json")
            activity = strava_activity(activity_id=2 ** 63 - 1)
            activity["id_str"] = str(2 ** 63 - 1)
            self.assertTrue(store.record(activity))
            self.assertEqual(set(store.load()), {str(2 ** 63 - 1)})


class PendingStoreTest(unittest.TestCase):
    def test_record_load_remove_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            store = title_sync.PendingStore(Path(directory) / "pending.json")
            self.assertEqual(store.load(), {})
            store.record(strava_activity(activity_id=111))
            store.record(strava_activity(activity_id=222))
            entries = store.load()
            self.assertEqual(set(entries), {"111", "222"})
            self.assertEqual(entries["111"]["sport_type"], "Ride")
            store.record(strava_activity(activity_id=111))  # 重复记不重复
            self.assertEqual(len(store.load()), 2)
            store.remove("111")
            self.assertEqual(set(store.load()), {"222"})

    def test_corrupt_file_loads_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.json"
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(title_sync.PendingStore(path).load(), {})

    def test_attempts_tracking(self):
        with tempfile.TemporaryDirectory() as directory:
            store = title_sync.PendingStore(Path(directory) / "pending.json")
            store.record(strava_activity(activity_id=111))
            store.mark_failed("111", "boom")
            entry = store.load()["111"]
            self.assertEqual(entry["attempts"], 1)
            self.assertEqual(entry["last_error"], "boom")
            store.mark_failed("111", "boom again")
            self.assertEqual(store.load()["111"]["attempts"], 2)


class RecordPendingTest(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            title_sync.record_title_pending(strava_activity(), dry_run=True,
                                            root=Path(directory))
            self.assertFalse((Path(directory) / ".strava_title_pending.json").exists())

    def test_old_activity_not_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            old = strava_activity(start="2026-11-01T07:00:00Z")
            title_sync.record_title_pending(old, root=Path(directory))
            self.assertEqual(title_sync.PendingStore(
                Path(directory) / ".strava_title_pending.json").load(), {})

    def test_missing_fields_not_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            broken = {"id": 999, "name": "x"}
            title_sync.record_title_pending(broken, root=Path(directory))
            self.assertFalse((Path(directory) / ".strava_title_pending.json").exists())

    def test_recent_activity_recorded(self):
        import datetime as dt
        recent = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        with tempfile.TemporaryDirectory() as directory:
            activity = strava_activity(start=recent.strftime("%Y-%m-%dT%H:%M:%SZ"))
            title_sync.record_title_pending(activity, root=Path(directory))
            entries = title_sync.PendingStore(
                Path(directory) / ".strava_title_pending.json").load()
            self.assertEqual(set(entries), {"1"})


class SyncOneTest(unittest.TestCase):
    def test_happy_path_renames_both_sides(self):
        com = FakeGarminClient([garmin_record()])
        cn = FakeGarminClient([{"activityId": 202, "activityName": "朝阳区 骑行",
                                "activityType": {"typeKey": "cycling"},
                                "startTimeLocal": "2026-12-02 21:55:27",
                                "distance": 10030.0}])
        outcome = title_sync.sync_one(strava_activity(name="晚间骑行 🌙"), com, cn)
        self.assertEqual(outcome["status"], "renamed")
        self.assertEqual(com.renames, [("101", "晚间骑行")])
        self.assertEqual(cn.renames, [("202", "晚间骑行")])

    def test_skips_when_already_equal(self):
        com = FakeGarminClient([garmin_record(name="晚间骑行")])
        cn = FakeGarminClient([{"activityId": 202, "activityName": "晚间骑行",
                                "activityType": {"typeKey": "cycling"},
                                "startTimeLocal": "2026-12-02 21:55:27",
                                "distance": 10030.0}])
        outcome = title_sync.sync_one(strava_activity(name="晚间骑行 🌙"), com, cn)
        self.assertEqual(outcome["status"], "skipped_equal")
        self.assertEqual(com.renames, [])
        self.assertEqual(cn.renames, [])

    def test_skips_when_cleaned_title_empty(self):
        com = FakeGarminClient([garmin_record()])
        cn = FakeGarminClient([])
        outcome = title_sync.sync_one(strava_activity(name="🌞🥶"), com, cn)
        self.assertEqual(outcome["status"], "skipped_empty")
        self.assertEqual(com.renames, [])
        self.assertEqual(cn.renames, [])

    def test_com_no_match_cn_still_renamed(self):
        com = FakeGarminClient([])
        cn = FakeGarminClient([{"activityId": 202, "activityName": "朝阳区 骑行",
                                "activityType": {"typeKey": "cycling"},
                                "startTimeLocal": "2026-12-02 21:55:27",
                                "distance": 10030.0}])
        outcome = title_sync.sync_one(strava_activity(name="晚间骑行 🌙"), com, cn)
        self.assertEqual(outcome["com"], "no_match")
        self.assertEqual(outcome["cn"], "renamed")
        self.assertEqual(cn.renames, [("202", "晚间骑行")])

    def test_rename_failure_reports_error(self):
        com = FakeGarminClient([garmin_record()])
        com.fail_rename_ids.add("101")
        cn = FakeGarminClient([])
        outcome = title_sync.sync_one(strava_activity(name="晚间骑行 🌙"), com, cn)
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("101", outcome["error"])

    def test_unconfigured_cn_is_terminal_not_failed(self):
        com = FakeGarminClient([garmin_record()])
        outcome = title_sync.sync_one(strava_activity(name="晚间骑行 🌙"), com, None)
        self.assertEqual(outcome["status"], "renamed")
        self.assertEqual(outcome["cn"], "unconfigured")

    def test_renames_when_type_differs(self):
        # sync_one 一层：Strava TrailRun 对佳明 hiking，时间距离都对得上就改名。
        com = FakeGarminClient([garmin_record(type_key="hiking")])
        cn = FakeGarminClient([])
        outcome = title_sync.sync_one(
            strava_activity(name="白云山 ☁️", sport_type="TrailRun"), com, cn)
        self.assertEqual(outcome["status"], "renamed")
        self.assertEqual(com.renames, [("101", "白云山")])

    def test_dry_run_does_not_rename(self):
        com = FakeGarminClient([garmin_record()])
        cn = FakeGarminClient([])
        outcome = title_sync.sync_one(strava_activity(name="晚间骑行 🌙"), com, cn,
                                      dry_run=True)
        self.assertEqual(outcome["status"], "would_rename")
        self.assertEqual(com.renames, [])


class GarminRecordIndexTest(unittest.TestCase):
    def _client(self, records):
        with patch("title_sync._build_garth_client"):
            return title_sync.GarthActivityClient("garmin.com", "unused.enc", records)

    def test_batch_sync_normalizes_each_record_only_once(self):
        records = [garmin_record(), garmin_record(
            activity_id=102, start_local="2026-12-03 21:55:27")]
        client = self._client(records)
        with patch("title_sync.normalize_garmin_record",
                   wraps=title_sync.normalize_garmin_record) as normalize:
            for _ in range(2):
                outcome = title_sync.sync_one(strava_activity(), client, None, dry_run=True)
                self.assertEqual(outcome["com"], "would_rename")
        self.assertEqual(normalize.call_count, len(records))

    def test_id_index_preserves_first_duplicate_and_updates_live_records(self):
        first = garmin_record(name="第一个名字")
        first["_index"] = 7
        second = {"activityId": 101, "activityName": "第二个名字", "_index": 8}
        client = self._client([first, second])
        self.assertEqual(client.current_name(101), "第一个名字")
        self.assertEqual(client._cached_index("101"), 7)
        client._update_cached_name(101, "新名字")
        self.assertEqual((first["name"], second["activityName"]), ("新名字", "新名字"))
        first["name"] = "续跑覆盖的名字"
        self.assertEqual(client.current_name("101"), "续跑覆盖的名字")

    def test_record_assignment_invalidates_date_and_id_indexes(self):
        old = garmin_record()
        client = self._client([old])
        old_start = title_sync.garmin_start(old)
        self.assertIs(client.find(old_start, 10030, "cycling"), old)
        self.assertEqual(client.current_name(101), old["name"])
        replacement = garmin_record(activity_id=202, name="替换记录",
                                    start_local="2026-12-03 21:55:27")
        client.records = [replacement]
        self.assertIsNone(client.find(old_start, 10030, "cycling"))
        self.assertIs(client.find(title_sync.garmin_start(replacement), 10030, "cycling"),
                      replacement)
        self.assertIsNone(client.current_name(101))
        self.assertEqual(client.current_name(202), "替换记录")
        with patch.object(client, "list_page", return_value=[]):
            client.load_all_records()
        self.assertIsNone(client.find(old_start, 10030, "cycling"))
        self.assertIsNone(client.current_name(202))

    def test_failed_index_build_is_retried_from_complete_snapshot(self):
        records = [garmin_record(), garmin_record(
            activity_id=202, start_local="2026-12-03 21:55:27")]
        client = self._client(records)
        normalized = [title_sync.normalize_garmin_record(record) for record in records]
        activity = strava_activity(start="2026-12-03T13:55:27Z")
        with patch("title_sync.normalize_garmin_record", side_effect=[
                normalized[0], ValueError("synthetic parse failure"), *normalized]):
            failed = title_sync.sync_one(activity, client, None, dry_run=True)
            retried = title_sync.sync_one(activity, client, None, dry_run=True)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual((retried["status"], retried["com_id"]), ("would_rename", "202"))


class VerifyRetryTest(unittest.TestCase):
    def _client(self, domain):
        client = title_sync.GarthActivityClient.__new__(title_sync.GarthActivityClient)
        client.domain = domain
        client.token_path = Path("/tmp/nope.enc")
        client.records = []
        client.persist_token = lambda: None
        return client

    def test_com_verify_retries_after_stale_read(self):
        client = self._client("garmin.com")
        client.records = [garmin_record(name="旧名")]
        fake = MagicMock()
        fake.connectapi.side_effect = [
            None, {"activityName": "旧名"}, {"activityName": "新名"}]
        client.client = fake
        with patch("time.sleep") as sleep:
            self.assertTrue(client.rename(101, "新名"))
        self.assertEqual(fake.connectapi.call_count, 3)
        self.assertEqual(client.current_name(101), "新名")
        sleep.assert_called_once_with(title_sync.VERIFY_DELAY_S)

    def test_cn_verify_retries_after_stale_list_read(self):
        client = self._client("garmin.cn")
        client.records = [{"activityId": 202, "activityName": "旧名", "_index": 0}]
        reads = {"count": 0}

        def list_page(start, limit):
            reads["count"] += 1
            name = "旧名" if reads["count"] == 1 else "新名"
            return [{"activityId": 202, "activityName": name}]

        client.list_page = list_page
        fake = MagicMock()
        fake.connectapi.return_value = None
        client.client = fake
        with patch("time.sleep"):
            self.assertTrue(client.rename(202, "新名"))
        self.assertEqual(reads["count"], 2)

    def test_verify_still_fails_after_retries(self):
        client = self._client("garmin.com")
        client.records = [garmin_record(name="旧名")]
        fake = MagicMock()
        fake.connectapi.side_effect = [
            None, {"activityName": "旧名"}, {"activityName": "旧名"},
            {"activityName": "旧名"}]
        client.client = fake
        with patch("time.sleep"):
            with self.assertRaises(title_sync.GarminError):
                client.rename(101, "新名")
        self.assertEqual(fake.connectapi.call_count, 4)  # PUT + 3 次回读
        self.assertEqual(client.current_name(101), "旧名")


class FailureQueueTest(unittest.TestCase):
    def test_entry_format(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "failed.jsonl"
            title_sync.report_failure(path, "strava-title-sync-daily",
                                      "Strava 标题同步", "boom", attempt=3)
            entry = json.loads(path.read_text(encoding="utf-8").strip())
            self.assertEqual(entry["job_id"], "strava-title-sync-daily")
            self.assertEqual(entry["job_title"], "Strava 标题同步")
            self.assertEqual(entry["attempt"], 3)
            self.assertEqual(entry["error"], "boom")
            self.assertIn("failed_at", entry)


class RunBackfillIdsFileTest(unittest.TestCase):
    """--ids-file 只处理文件里的活动（并行分片），分页路径不受影响。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_dir = Path(self.tmp.name) / "logs"
        self.log_dir.mkdir()
        (self.log_dir / "com-activities.json").write_text(
            json.dumps([garmin_record()]), encoding="utf-8")
        (self.log_dir / "cn-activities.json").write_text(
            json.dumps([garmin_record(activity_id=201)]), encoding="utf-8")
        self.com = FakeGarminClient([garmin_record()])
        self.cn = FakeGarminClient([garmin_record(activity_id=201)])
        self.progress_path = Path(self.tmp.name) / "progress.json"
        self.ids_path = Path(self.tmp.name) / "ids.json"

    def _run(self, argv):
        tracker_cls = MagicMock()
        tracker_cls.return_value.check_budget.return_value = (True, "")
        patches = [
            patch("title_sync.build_com_client", return_value=self.com),
            patch("title_sync.build_cn_client", return_value=self.cn),
            patch("title_sync._backfill_config", return_value={}),
            patch("title_backfill.time.sleep"),
            patch("api_usage.UsageTracker", tracker_cls),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return title_backfill.run_backfill(argv)

    def test_ids_file_processes_only_listed_and_skips_done(self):
        activities = [
            strava_activity(activity_id=1),
            strava_activity(activity_id=2, name="午间跑步 🌞",
                            start="2026-12-03T04:00:00Z", distance=5000.0,
                            sport_type="Run"),
            strava_activity(activity_id=3, name="晚间骑行 🌙",
                            start="2026-12-03T14:00:00Z", distance=8000.0,
                            sport_type="Ride"),
        ]
        self.ids_path.write_text(json.dumps(activities), encoding="utf-8")
        self.progress_path.write_text(json.dumps({
            "started_at": "2026-12-05T00:00:00+08:00",
            "counts": {"processed": 0, "renamed": 0, "skipped_equal": 0,
                       "skipped_empty": 0, "no_match": 0, "failed": 0},
            "done_ids": ["3"], "failures": {}, "renamed": {"com": {}, "cn": {}},
        }), encoding="utf-8")
        with patch("title_backfill.strava_read_strava") as list_mock:
            list_mock.side_effect = AssertionError("分页不应在 ids-file 模式调用")
            rc = self._run(["--ids-file", str(self.ids_path),
                            "--log-dir", str(self.log_dir),
                            "--progress-file", str(self.progress_path),
                            "--max-items", "0", "--max-minutes", "30"])
        self.assertEqual(rc, 0)
        list_mock.assert_not_called()
        progress = json.loads(self.progress_path.read_text(encoding="utf-8"))
        self.assertEqual(sorted(progress["done_ids"], key=int), ["1", "2", "3"])
        self.assertEqual(progress["counts"]["processed"], 2)
        self.assertEqual(progress["counts"]["renamed"], 1)
        self.assertEqual(progress["counts"]["no_match"], 1)
        # id 1 两边都改名，id 3 已做过不再处理
        self.assertEqual(self.com.renames, [("101", "晨跑")])
        self.assertEqual(self.cn.renames, [("201", "晨跑")])

    def test_paging_path_still_works(self):
        batch = [strava_activity(activity_id=1)]
        with patch("title_backfill.strava_read_strava",
                   return_value=batch) as list_mock:
            rc = self._run(["--log-dir", str(self.log_dir),
                            "--progress-file", str(self.progress_path),
                            "--max-items", "0", "--max-minutes", "30"])
        self.assertEqual(rc, 0)
        list_mock.assert_called_once()
        self.assertEqual(self.com.renames, [("101", "晨跑")])


if __name__ == "__main__":
    unittest.main()
