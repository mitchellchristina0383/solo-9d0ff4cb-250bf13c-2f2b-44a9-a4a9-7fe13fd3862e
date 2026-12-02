"""存储层与 HTTP API 自测。

运行：
  PYTHONPATH=. python3 -I -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest

from app import create_app
from app.store import (
    ChainBroken,
    InvalidVibration,
    MissingSegment,
    RecordNotFound,
    RepairNotNeeded,
    RepairWriteFailed,
    SimulatedFailure,
    SnapshotStore,
    VerificationError,
)


class StoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        self.store = SnapshotStore(self.data_root)

    def seg(self, snap, name: str):
        return next(s for s in snap.segments if s.name == name)


class SeedAndPruneTests(StoreTestBase):
    def test_seed_snapshot_ranges(self):
        snap = self.store.current()
        self.assertEqual(snap.version, 1)
        names = [s.name for s in snap.segments]
        self.assertEqual(names, ["白班", "晚班", "夜班"])
        day = self.seg(snap, "白班")
        self.assertEqual((day.min_value, day.max_value), (2.4, 6.2))
        night = self.seg(snap, "夜班")
        self.assertEqual((night.min_value, night.max_value), (5.9, 9.1))

    def test_query_prunes_disjoint_segments_and_lists_opened_files(self):
        # [7.5, 10]：白班 max=6.2、晚班 max=7.1 均不相交，只有夜班被打开
        result = self.store.query(7.5, 10.0)
        self.assertEqual([s["name"] for s in result.skipped_segments], ["白班", "晚班"])
        self.assertEqual(len(result.opened_files), 1)
        self.assertTrue(result.opened_files[0].endswith("night.csv"))
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})
        self.assertEqual(result.version, self.store.current().version)

    def test_query_without_pruning_opens_all(self):
        result = self.store.query(0.0, 100.0)
        self.assertEqual(result.skipped_segments, [])
        self.assertEqual(len(result.opened_files), 3)
        self.assertEqual(len(result.hits), 12)


class CorrectionTests(StoreTestBase):
    def test_correction_crosses_into_query_range(self):
        # R0003 = 4.7 不在 [5.5, 6.0]；更正为 5.8 后跨入
        before = self.store.query(5.5, 6.0)
        self.assertNotIn("R0003", {h["record_id"] for h in before.hits})

        info = self.store.correct("R0003", 5.8)
        self.assertEqual(info["version"], 2)
        self.assertEqual(info["old_value"], 4.7)
        self.assertEqual(info["new_value"], 5.8)

        after = self.store.query(5.5, 6.0)
        ids = {h["record_id"] for h in after.hits}
        self.assertIn("R0003", ids)
        # 同段最大值不变、最小值由 2.4 仍为 2.4，R0003 所在白班范围被重算
        day = self.seg(self.store.current(), "白班")
        self.assertEqual((day.min_value, day.max_value), (2.4, 6.2))

    def test_correction_crosses_out_of_query_range(self):
        # R0007 = 5.5 在 [5.0, 6.0]；更正为 2.0 后跨出，并拉低晚班最小值
        before = self.store.query(5.0, 6.0)
        self.assertIn("R0007", {h["record_id"] for h in before.hits})

        self.store.correct("R0007", 2.0)
        after = self.store.query(5.0, 6.0)
        self.assertNotIn("R0007", {h["record_id"] for h in after.hits})

        evening = self.seg(self.store.current(), "晚班")
        self.assertEqual(evening.min_value, 2.0)
        self.assertEqual(evening.max_value, 7.1)
        # 晚班最小值 2.0 与 [5.0,6.0] 仍有交集（max=7.1），段不会被误剪枝
        self.assertIn("晚班", [s["name"] for s in after.considered_segments])

    def test_old_version_files_remain_immutable_after_correction(self):
        old_path = self.seg(self.store.current(), "白班").path
        with open(old_path, encoding="utf-8") as f:
            old_content = f.read()
        self.store.correct("R0003", 5.8)
        with open(old_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), old_content)  # 旧版文件未被改写

    def test_record_not_found(self):
        with self.assertRaises(RecordNotFound):
            self.store.correct("R9999", 1.0)
        self.assertEqual(self.store.current().version, 1)

    def test_invalid_vibration(self):
        with self.assertRaises(InvalidVibration):
            self.store.correct("R0003", "不是数字")
        self.assertEqual(self.store.current().version, 1)


class FailureTests(StoreTestBase):
    def test_simulated_failure_keeps_old_reading_and_ranges(self):
        before_snap = self.store.current()
        before_record = self.store.get_record("R0003")
        before_listing = set(os.listdir(os.path.join(self.data_root, "versions")))

        with self.assertRaises(SimulatedFailure):
            self.store.correct("R0003", 5.8, simulate_failure=True)

        # 版本指针未变、旧读数未变、旧范围未变
        self.assertEqual(self.store.current().version, 1)
        self.assertEqual(self.store.get_record("R0003")["vibration"], before_record["vibration"])
        self.assertEqual(
            [(s.name, s.min_value, s.max_value) for s in self.store.current().segments],
            [(s.name, s.min_value, s.max_value) for s in before_snap.segments],
        )
        # 半成品临时目录已清理，没有留下半版本
        after_listing = set(os.listdir(os.path.join(self.data_root, "versions")))
        self.assertEqual(before_listing, after_listing)

        # 失败后查询仍按旧读数/旧范围工作
        result = self.store.query(5.5, 6.0)
        self.assertNotIn("R0003", {h["record_id"] for h in result.hits})
        self.assertEqual(result.version, 1)


class ConcurrencyTests(StoreTestBase):
    def test_queries_complete_while_correction_runs_and_are_version_consistent(self):
        errors: list[str] = []
        query_log: list[dict] = []
        barrier = threading.Barrier(2)

        def worker_query():
            barrier.wait()
            for _ in range(50):
                r = self.store.query(4.0, 6.0)
                # 独立重读该查询所声明版本的全部 CSV，校验命中集合与快照版本一致
                expected = set()
                for seg in self.store._load_snapshot(r.version).segments:
                    if not seg.disjoint(r.low, r.high):
                        for row in self.store._read_csv(seg.path):
                            value = float(row["vibration"])
                            if r.low <= value <= r.high:
                                expected.add(row["record_id"])
                query_log.append(
                    {"version": r.version, "ids": {h["record_id"] for h in r.hits}}
                )
                if {h["record_id"] for h in r.hits} != expected:
                    errors.append("查询命中与所声明版本文件不一致")

        def worker_correct():
            barrier.wait()
            # 多次更正制造版本切换
            self.store.correct("R0003", 5.8)
            self.store.correct("R0003", 3.3)
            self.store.correct("R0003", 5.9)

        tq = threading.Thread(target=worker_query)
        tc = threading.Thread(target=worker_correct)
        tq.start()
        tc.start()
        tq.join()
        tc.join()

        self.assertEqual(errors, [])
        self.assertTrue(query_log, "查询线程应至少完成一次查询")
        versions = {q["version"] for q in query_log}
        # 更正期间查询照常完成，且观察到了新旧多个版本
        self.assertTrue(versions.issubset({1, 2, 3, 4}))
        self.assertGreaterEqual(len(versions), 2)
        self.assertEqual(self.store.current().version, 4)
        self.assertEqual(self.store.get_record("R0003")["vibration"], 5.9)


class MissingSegmentTests(StoreTestBase):
    def _remove(self, segment_name: str) -> str:
        seg = self.seg(self.store.current(), segment_name)
        os.remove(seg.path)
        return seg.path

    def test_query_needing_missing_segment_reports_missing_others_still_work(self):
        self._remove("晚班")  # 晚班范围 3.6~7.1
        # 需要晚班的区间 → 报缺段
        with self.assertRaises(MissingSegment) as ctx:
            self.store.query(4.0, 6.0)
        self.assertEqual(ctx.exception.version, 1)
        self.assertEqual([s["name"] for s in ctx.exception.segments], ["晚班"])
        # 与缺失段不相交的区间照常完成（白班 2.4~6.2 仍有交集，夜班也参与）
        result = self.store.query(8.0, 9.5)
        self.assertEqual([s["name"] for s in result.skipped_segments], ["白班", "晚班"])
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})
        self.assertEqual(result.version, 1)

    def test_query_pruned_missing_segment_does_not_error(self):
        self._remove("晚班")
        # [7.5,10] 与晚班不相交：即便晚班文件缺失，也不应报错
        result = self.store.query(7.5, 10.0)
        self.assertEqual([s["name"] for s in result.skipped_segments], ["白班", "晚班"])
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})

    def test_correct_requires_complete_current_version(self):
        self._remove("晚班")
        with self.assertRaises(MissingSegment):
            self.store.correct("R0001", 2.5)
        self.assertEqual(self.store.current().version, 1)
        self.assertEqual(self.store.get_record("R0001")["vibration"], 2.4)

    def test_get_record_reports_missing_when_not_found_elsewhere(self):
        self._remove("晚班")
        with self.assertRaises(MissingSegment):
            self.store.get_record("R9999")
        self.assertEqual(self.store.get_record("R0001")["vibration"], 2.4)

    def test_missing_segments_api_lists_missing(self):
        self._remove("晚班")
        app = create_app(data_root=self.data_root)
        data = app.test_client().get("/api/segments").get_json()
        self.assertEqual([m["name"] for m in data["missing_segments"]], ["晚班"])
        self.assertEqual(
            [s["missing"] for s in data["segments"]], [False, True, False]
        )


class RepairTests(StoreTestBase):
    def _remove(self, segment_name: str) -> str:
        seg = self.seg(self.store.current(), segment_name)
        os.remove(seg.path)
        return seg.path

    def _correct_many(self):
        # 多次更正：既有跨段影响，也有同段多次改写
        self.store.correct("R0003", 5.8)   # v2 白班 R0003 4.7→5.8
        self.store.correct("R0007", 2.0)   # v3 晚班 R0007 5.5→2.0
        self.store.correct("R0003", 3.3)   # v4 白班再次更正 5.8→3.3
        self.store.correct("R0006", 6.9)   # v5 晚班 R0006 4.2→6.9

    def test_repair_after_multiple_corrections_restores_current_readings(self):
        self._correct_many()
        self.assertEqual(self.store.current().version, 5)
        expected = {
            "R0003": 3.3, "R0007": 2.0, "R0006": 6.9,
        }
        self._remove("晚班")
        self._remove("白班")
        result = self.store.repair_missing(1, segments=["晚班", "白班"])
        self.assertEqual(result["version"], 6)
        self.assertEqual(result["ancestor_version"], 1)
        self.assertEqual(set(result["repaired_segments"]), {"白班", "晚班"})
        # 逐笔核对覆盖了影响重建段的更正（v2/v3/v4/v5 共 4 笔）
        self.assertEqual(
            [(c["version"], c["record_id"]) for c in result["verified_corrections"]],
            [(2, "R0003"), (3, "R0007"), (4, "R0003"), (5, "R0006")],
        )
        for rid, value in expected.items():
            self.assertAlmostEqual(self.store.get_record(rid)["vibration"], value)
        # 重建后行数与极值仍与当前清单一致（repair 已内部校验，这里再复核一次）
        snap = self.store.current()
        for seg in snap.segments:
            rows = self.store._read_csv(seg.path)
            values = [float(r["vibration"]) for r in rows]
            self.assertEqual(len(rows), seg.record_count)
            self.assertAlmostEqual(min(values), seg.min_value)
            self.assertAlmostEqual(max(values), seg.max_value)
        # 重建后区间查询恢复正常（全量区间应命中全部 12 条）
        q = self.store.query(0.0, 10.0)
        self.assertEqual(q.version, 6)
        self.assertEqual(len(q.hits), 12)
        self.assertIn("R0006", {h["record_id"] for h in self.store.query(6.0, 7.2).hits})

    def test_repair_with_later_ancestor_only_applies_remaining_corrections(self):
        self._correct_many()
        self._remove("晚班")
        result = self.store.repair_missing(3, segments=["晚班"])
        # 从 v3 恢复晚班：v4 是白班更正（不在重建段内，不影响晚班内容），v5 改写晚班 R0006
        self.assertEqual(
            [(c["version"], c["record_id"]) for c in result["verified_corrections"]],
            [(5, "R0006")],
        )
        self.assertAlmostEqual(self.store.get_record("R0007")["vibration"], 2.0)
        self.assertAlmostEqual(self.store.get_record("R0006")["vibration"], 6.9)

    def test_repair_again_after_more_corrections(self):
        self._correct_many()
        self._remove("晚班")
        self.store.repair_missing(1, segments=["晚班"])  # v6 重建晚班
        self.store.correct("R0008", 4.4)                  # v7 晚班 7.1→4.4
        self._remove("晚班")
        # 已发布的 v6 是重建版本（无 correction 但有 repair 记录），链路应仍然完整
        result = self.store.repair_missing(1, segments=["晚班"])
        self.assertEqual(result["version"], 8)
        self.assertEqual(
            [(c["version"], c["record_id"]) for c in result["verified_corrections"]],
            [(3, "R0007"), (5, "R0006"), (7, "R0008")],
        )
        self.assertAlmostEqual(self.store.get_record("R0008")["vibration"], 4.4)
        self.assertAlmostEqual(self.store.get_record("R0006")["vibration"], 6.9)
        self.assertEqual(len(self.store.query(0.0, 10.0).hits), 12)

    def test_repair_persists_across_restart(self):
        self._correct_many()
        self._remove("晚班")
        self.store.repair_missing(1, segments=["晚班"])
        repaired_version = self.store.current().version
        # 模拟重启：新建 store 从 CURRENT 读取
        restarted = SnapshotStore(self.data_root)
        self.assertEqual(restarted.current().version, repaired_version)
        self.assertAlmostEqual(restarted.get_record("R0006")["vibration"], 6.9)
        self.assertAlmostEqual(restarted.get_record("R0007")["vibration"], 2.0)
        # 4.0~7.0：白班 R0004(6.2)、晚班 R0006(6.9)、夜班 R0009(5.9)/R0010(6.8)
        self.assertEqual(len(restarted.query(4.0, 7.0).hits), 4)

    def test_broken_chain_is_rejected_and_state_preserved(self):
        self._correct_many()
        self._remove("晚班")
        before_version = self.store.current().version
        # 删除链路中一版的 manifest，制造断档
        os.remove(
            os.path.join(self.data_root, "versions", "v000004", "manifest.json")
        )
        before_dirs = sorted(os.listdir(os.path.join(self.data_root, "versions")))
        with self.assertRaises(ChainBroken) as ctx:
            self.store.repair_missing(1, segments=["晚班"])
        self.assertIn("v000004", str(ctx.exception))
        self.assertEqual(self.store.current().version, before_version)
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.data_root, "versions"))), before_dirs
        )
        # 缺段仍在，说明未发布半成品
        with self.assertRaises(MissingSegment):
            self.store.query(4.0, 6.0)
        # 断档在 v4，任何更新版本也无法跨越；从 v3 起仍会因 v4 断档被拒
        with self.assertRaises(ChainBroken):
            self.store.repair_missing(3, segments=["晚班"])
        self.assertEqual(self.store.current().version, before_version)

    def test_verification_mismatch_is_rejected(self):
        self._correct_many()
        self._remove("晚班")
        manifest_path = os.path.join(self.data_root, "versions", "v000005", "manifest.json")
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        # 篡改更正前读数，使回放时与重建值不符
        manifest["correction"]["old_value"] = 123.0
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False)
        before_version = self.store.current().version
        with self.assertRaises(VerificationError) as ctx:
            self.store.repair_missing(1, segments=["晚班"])
        self.assertIn("old_value", str(ctx.exception))
        self.assertEqual(self.store.current().version, before_version)

    def test_range_mismatch_with_current_manifest_is_rejected(self):
        self._correct_many()
        self._remove("晚班")
        # 篡改当前清单中晚班的极值，使重建结果与清单不一致
        manifest_path = os.path.join(self.data_root, "versions", "v000005", "manifest.json")
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        for item in manifest["segments"]:
            if item["name"] == "晚班":
                item["min_value"] = 0.5
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False)
        self.store._snapshot = self.store._load_snapshot(self.store.current().version)
        with self.assertRaises(VerificationError) as ctx:
            self.store.repair_missing(1, segments=["晚班"])
        self.assertIn("min_value", str(ctx.exception))

    def test_simulated_write_failure_keeps_state(self):
        self._correct_many()
        self._remove("晚班")
        before_version = self.store.current().version
        before_dirs = sorted(os.listdir(os.path.join(self.data_root, "versions")))
        with self.assertRaises(RepairWriteFailed):
            self.store.repair_missing(1, segments=["晚班"], simulate_write_failure=True)
        self.assertEqual(self.store.current().version, before_version)
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.data_root, "versions"))), before_dirs
        )

    def test_repair_not_needed(self):
        with self.assertRaises(RepairNotNeeded):
            self.store.repair_missing(1)

    def test_repair_rejects_bad_ancestor_and_non_missing_segment(self):
        self._correct_many()
        self._remove("晚班")
        with self.assertRaises(Exception):
            self.store.repair_missing(5)  # 当前版本不能作为祖先
        with self.assertRaises(Exception):
            self.store.repair_missing(1, segments=["白班"])  # 白班并未缺失
        self.assertEqual(self.store.current().version, 5)

    def test_ancestor_candidates_report_chain_status(self):
        self._correct_many()
        self._remove("晚班")
        os.remove(os.path.join(self.data_root, "versions", "v000004", "manifest.json"))
        cands = {c["version"]: c for c in self.store.ancestor_versions()}
        self.assertNotIn(5, cands)  # 当前版本不在祖先列表
        # 回放链从祖先的下一版开始：v3 只需 v4→v5，链路完整；
        # v1/v2 需要跨过缺失的 v4 manifest，而 v4 自身不可读
        self.assertTrue(cands[3]["chain_intact"])
        self.assertFalse(cands[1]["chain_intact"])
        self.assertFalse(cands[4]["manifest_readable"])
        self.assertIn("v000004", cands[1]["chain_error"])


class RepairHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        self.app = create_app(data_root=self.data_root)
        self.client = self.app.test_client()

    def _correct(self, rid, value):
        resp = self.client.post("/api/correct", json={"record_id": rid, "new_value": value})
        self.assertEqual(resp.status_code, 200)

    def _remove(self, name):
        store = self.app.extensions["vibration_store"]
        seg = next(s for s in store.current().segments if s.name == name)
        os.remove(seg.path)

    def test_query_api_reports_missing_segment_with_409(self):
        self._remove("晚班")
        resp = self.client.get("/api/query?low=4&high=6")
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data["kind"], "missing_segment")
        self.assertEqual([m["name"] for m in data["missing_segments"]], ["晚班"])
        # 其余查询照常
        ok = self.client.get("/api/query?low=8&high=9.5")
        self.assertEqual(ok.status_code, 200)

    def test_repair_candidates_and_repair_endpoint(self):
        self._correct("R0003", 5.8)
        self._correct("R0007", 2.0)
        self._remove("晚班")
        cands = self.client.get("/api/repair/candidates").get_json()
        self.assertEqual(cands["version"], 3)
        self.assertEqual([m["name"] for m in cands["missing_segments"]], ["晚班"])
        self.assertTrue(all(a["chain_intact"] for a in cands["ancestors"]))

        resp = self.client.post(
            "/api/repair", json={"ancestor_version": 1, "segments": ["晚班"]}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["version"], 4)
        # 逐笔核对链路中的两次更正；其中只有晚班的 R0007 需要改动重建内容
        self.assertEqual(
            [(c["version"], c["record_id"]) for c in data["verified_corrections"]],
            [(3, "R0007")],
        )
        self.assertTrue(all(c["ok"] for c in data["checks"]))
        # 修复后可查询到恢复的读数（R0007 已被更正为 2.0，不在区间内；
        # R0006=4.2、R0008=7.1 仍在晚班段且应可查）
        q = self.client.get("/api/query?low=5&high=7.2").get_json()
        self.assertEqual(q["version"], 4)
        self.assertIn("R0008", {h["record_id"] for h in q["hits"]})
        self.assertNotIn("R0007", {h["record_id"] for h in q["hits"]})
        self.assertEqual(self.client.get("/api/records/R0007").get_json()["record"]["vibration"], 2.0)

    def test_repair_endpoint_chain_broken_returns_error_and_keeps_state(self):
        self._correct("R0003", 5.8)
        self._correct("R0007", 2.0)
        self._remove("晚班")
        os.remove(os.path.join(self.data_root, "versions", "v000002", "manifest.json"))
        resp = self.client.post(
            "/api/repair", json={"ancestor_version": 1, "segments": ["晚班"]}
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data["kind"], "chain_broken")
        self.assertEqual(data["version"], 3)
        self.assertEqual(self.client.get("/api/segments").get_json()["version"], 3)

    def test_repair_endpoint_simulated_write_failure(self):
        # 模拟写入失败需要一个可用的祖先版本（修复时先在网页上选祖先再勾选）
        self._correct("R0003", 5.8)
        self._remove("晚班")
        resp = self.client.post(
            "/api/repair",
            json={"ancestor_version": 1, "segments": ["晚班"], "simulate_write_failure": True},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["kind"], "write_failed")
        self.assertEqual(self.client.get("/api/segments").get_json()["version"], 2)


class HttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        app = create_app(data_root=os.path.join(self.tmp.name, "data"))
        self.client = app.test_client()

    def test_query_api_includes_opened_files(self):
        resp = self.client.get("/api/query?low=7.5&high=10")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(data["opened_files"]), 1)
        self.assertTrue(data["opened_files"][0].endswith("night.csv"))

    def test_correct_api_success_then_simulated_failure(self):
        resp = self.client.post(
            "/api/correct",
            json={"record_id": "R0003", "new_value": 5.8},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["version"], 2)

        resp = self.client.post(
            "/api/correct",
            json={"record_id": "R0003", "new_value": 9.9, "simulate_failure": True},
        )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["kind"], "simulated_failure")

        # 失败后仍是 v2，读数 5.8
        resp = self.client.get("/api/records/R0003")
        self.assertEqual(resp.get_json()["record"]["vibration"], 5.8)
        seg = self.client.get("/api/segments").get_json()
        self.assertEqual(seg["version"], 2)

    def test_correct_api_record_not_found_and_bad_value(self):
        resp = self.client.post("/api/correct", json={"record_id": "NOPE", "new_value": 1})
        self.assertEqual(resp.status_code, 404)
        resp = self.client.post("/api/correct", json={"record_id": "R0003", "new_value": "x"})
        self.assertEqual(resp.status_code, 400)

    def test_bad_query_params(self):
        resp = self.client.get("/api/query?low=a&high=b")
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
