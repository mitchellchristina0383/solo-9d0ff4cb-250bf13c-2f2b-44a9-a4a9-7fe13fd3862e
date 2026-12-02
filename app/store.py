"""快照式数据存储。

核心设计：每次更正生成一个*新版本目录*（复制全部段 CSV 并改写命中的那一行），
再用原子替换的 ``CURRENT`` 指针发布版本。查询在开始时固定读取一次当前快照
（``Snapshot``），随后无论是段范围（manifest）还是实际 CSV 读数，都来自同一版本，
从而保证"每次查询的读数和段范围须来自同一版"。

并发模型（单进程多线程 / 单 gunicorn worker 多线程）：

* 查询不持写锁，固定快照后只读不可变的版本目录，更正期间照常完成；
* 更正持有写锁串行化，写新目录不触碰旧目录，最后原子发布；
* 更正失败（含模拟失败、校验失败）时清理半成品目录、不发布，旧快照与旧读数原样保留。
"""
from __future__ import annotations

import csv
import json
import math
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .sample_data import COLUMNS, write_seed


class StoreError(Exception):
    """存储层基础异常。"""


class RecordNotFound(StoreError):
    """更正的记录号在当前版本中不存在。"""


class InvalidVibration(StoreError):
    """更正的读数不是有效数字。"""


class SimulatedFailure(StoreError):
    """按请求模拟的更正失败。"""


class MissingSegment(StoreError):
    """当前版本中某个段的 CSV 文件缺失，无法完成需要该段的操作。"""

    def __init__(
        self,
        version: int,
        segments: List[Dict[str, Any]],
        message: Optional[str] = None,
    ) -> None:
        self.version = version
        self.segments = segments
        names = "、".join(s["name"] for s in segments) or "未知段"
        super().__init__(
            message
            or f"当前版本 v{version} 缺少段文件（{names}），请先在网页上重建缺失段"
        )


class RepairError(StoreError):
    """缺失段重建失败；失败时当前版本与所有旧版本保持原样。"""

    kind = "repair_error"


class RepairNotNeeded(RepairError):
    kind = "repair_not_needed"


class ChainBroken(RepairError):
    """祖先版本到当前版本之间的 manifest/更正链存在断档。"""

    kind = "chain_broken"


class VerificationError(RepairError):
    """逐笔核对更正前读数或重建后的行数/极值与当前清单不符。"""

    kind = "verification_failed"


class RepairWriteFailed(RepairError):
    """重建结果写入新版本失败（磁盘/权限等），未发布。"""

    kind = "write_failed"


@dataclass(frozen=True)
class Segment:
    name: str
    filename: str
    path: str
    min_value: float
    max_value: float
    record_count: int

    def disjoint(self, low: float, high: float) -> bool:
        """该段的当前最小/最大值与查询区间是否不相交。"""
        return self.max_value < low or self.min_value > high


@dataclass(frozen=True)
class Snapshot:
    version: int
    directory: str
    segments: List[Segment]


@dataclass(frozen=True)
class QueryResult:
    version: int
    low: float
    high: float
    hits: List[Dict[str, Any]]
    opened_files: List[str]
    skipped_segments: List[Dict[str, float]]
    considered_segments: List[Dict[str, float]]


def _missing_info(seg: Segment) -> Dict[str, Any]:
    return {
        "name": seg.name,
        "filename": seg.filename,
        "path": seg.path,
        "record_count": seg.record_count,
        "min_value": seg.min_value,
        "max_value": seg.max_value,
    }


class SnapshotStore:
    def __init__(self, data_root: str) -> None:
        self.data_root = os.path.abspath(data_root)
        self._lock = threading.Lock()
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        if not os.path.exists(os.path.join(self.data_root, "CURRENT")):
            write_seed(self.data_root, version=1)
        self._snapshot = self._load_snapshot(self._read_current_version())

    # ------------------------------------------------------------------ 内部
    def _version_dir(self, version: int) -> str:
        return os.path.join(self.data_root, "versions", f"v{version:06d}")

    def _read_current_version(self) -> int:
        with open(os.path.join(self.data_root, "CURRENT"), "r", encoding="utf-8") as f:
            return int(f.read().strip())

    def _load_snapshot(self, version: int) -> Snapshot:
        vdir = self._version_dir(version)
        with open(os.path.join(vdir, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if manifest["version"] != version:
            raise StoreError(f"manifest 版本号与目录不一致: {vdir}")
        segments = [
            Segment(
                name=item["name"],
                filename=item["filename"],
                path=os.path.join(vdir, item["filename"]),
                min_value=float(item["min_value"]),
                max_value=float(item["max_value"]),
                record_count=int(item["record_count"]),
            )
            for item in manifest["segments"]
        ]
        return Snapshot(version=version, directory=vdir, segments=segments)

    def _read_manifest(self, version: int) -> Dict[str, Any]:
        with open(
            os.path.join(self._version_dir(version), "manifest.json"),
            "r",
            encoding="utf-8",
        ) as f:
            manifest = json.load(f)
        if int(manifest.get("version", -1)) != version:
            raise StoreError(f"manifest 版本号与目录不一致: v{version:06d}")
        return manifest

    @staticmethod
    def _file_readable(path: str) -> bool:
        try:
            with open(path, "rb") as f:
                f.read(1)
            return True
        except OSError:
            return False

    def _snapshot_missing(self, directory: str, segments) -> List[Dict[str, Any]]:
        """指定版本目录下 CSV 文件缺失或不可读的段。"""
        return [
            {
                "name": seg.name,
                "filename": seg.filename,
                "path": os.path.join(directory, seg.filename),
                "record_count": seg.record_count,
                "min_value": seg.min_value,
                "max_value": seg.max_value,
            }
            for seg in segments
            if not self._file_readable(os.path.join(directory, seg.filename))
        ]

    def _missing_infos(self, snap: Snapshot) -> List[Dict[str, Any]]:
        """当前快照中 CSV 文件缺失或不可读的段。"""
        return self._snapshot_missing(snap.directory, snap.segments)

    def _next_version(self) -> int:
        versions = [self._read_current_version()]
        for entry in os.listdir(os.path.join(self.data_root, "versions")):
            if entry.startswith("v") and entry[1:].isdigit():
                versions.append(int(entry[1:]))
        return max(versions) + 1

    # ------------------------------------------------------------------ 只读
    def current(self) -> Snapshot:
        """返回当前不可变快照（引用原子可见，无需加锁）。"""
        return self._snapshot

    def get_record(self, record_id: str) -> Optional[Dict[str, Any]]:
        snap = self._snapshot
        missing: List[Dict[str, Any]] = []
        for seg in snap.segments:
            path = os.path.join(snap.directory, seg.filename)
            if not self._file_readable(path):
                missing.append(_missing_info(seg))
                continue
            for row in self._read_csv(path):
                if row["record_id"] == record_id:
                    row["segment"] = seg.name
                    row["vibration"] = float(row["vibration"])
                    return row
        if missing:
            # 记录可能就在缺失段中，无法确认"不存在"
            raise MissingSegment(snap.version, missing)
        return None

    @staticmethod
    def _read_csv(path: str) -> List[Dict[str, str]]:
        with open(path, "r", newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def query(self, low: float, high: float) -> QueryResult:
        """振动值区间查询。

        先以当前快照中每段的 min/max 做剪枝（不相交的段根本不打开），
        再打开剩余段 CSV 逐行过滤。命中记录、实际打开文件、段范围全部来自同一快照。

        缺段处理：只在*需要打开*缺失段时才报 :class:`MissingSegment`（提示缺段及原
        因）；被剪枝跳过的不需要的缺失段不影响查询，其余段照常完成 —— 因此对缺失段
        范围之外的查询仍可正常使用。
        """
        if low > high:
            raise StoreError("查询下限不得大于上限")
        snap = self._snapshot  # 整次查询固定同一版
        hits: List[Dict[str, Any]] = []
        opened_files: List[str] = []
        skipped: List[Dict[str, float]] = []
        considered: List[Dict[str, float]] = []
        missing_needed: List[Dict[str, Any]] = []

        for seg in snap.segments:
            path = os.path.join(snap.directory, seg.filename)
            seg_info = {
                "name": seg.name,
                "filename": seg.filename,
                "min_value": seg.min_value,
                "max_value": seg.max_value,
            }
            if seg.disjoint(low, high):
                skipped.append(seg_info)
                continue
            considered.append(seg_info)
            if not self._file_readable(path):
                missing_needed.append(_missing_info(seg))
                continue
            opened_files.append(path)
            for row in self._read_csv(path):
                value = float(row["vibration"])
                if low <= value <= high:
                    hits.append(
                        {
                            "record_id": row["record_id"],
                            "shift": row["shift"],
                            "vibration": value,
                            "note": row["note"],
                            "segment": seg.name,
                        }
                    )

        if missing_needed:
            # 该区间需要读取缺失段；不能返回"其余段的部分命中"却声称结果完整
            raise MissingSegment(
                snap.version,
                missing_needed,
                f"区间 [{low}, {high}] 需要读取当前版本 v{snap.version} 中缺失的段："
                + "、".join(s["name"] for s in missing_needed)
                + "；请先在网页上重建缺失段，其余查询不受影响",
            )

        hits.sort(key=lambda r: r["record_id"])
        return QueryResult(
            version=snap.version,
            low=low,
            high=high,
            hits=hits,
            opened_files=opened_files,
            skipped_segments=skipped,
            considered_segments=considered,
        )

    # ------------------------------------------------------------------ 更正
    def correct(
        self,
        record_id: str,
        new_value: Any,
        simulate_failure: bool = False,
    ) -> Dict[str, Any]:
        """按记录号更正读数，成功则发布新版本；任何失败都保留旧版本不动。"""
        try:
            new_value = float(new_value)
        except (TypeError, ValueError) as exc:
            raise InvalidVibration(f"读数必须是数字，收到: {new_value!r}") from exc

        record_id = str(record_id).strip()
        if not record_id:
            raise StoreError("记录号不能为空")

        with self._lock:
            base = self._snapshot  # 以当前最新版为基线
            missing = self._missing_infos(base)
            if missing:
                # 更正需要复制基线版本的全部段；缺段时不能生成残缺新版本
                raise MissingSegment(base.version, missing)
            old_value: Optional[float] = None
            target_file: Optional[str] = None
            target_shift: Optional[str] = None
            target_note: Optional[str] = None

            for seg in base.segments:
                for row in self._read_csv(seg.path):
                    if row["record_id"] == record_id:
                        old_value = float(row["vibration"])
                        target_file = seg.filename
                        target_shift = row["shift"]
                        target_note = row["note"]
                        break
                if target_file is not None:
                    break

            if target_file is None:
                raise RecordNotFound(f"当前版本 v{base.version} 中找不到记录 {record_id}")

            new_version = self._next_version()
            new_dir = self._version_dir(new_version)
            # 半成品放在临时目录，失败整体删除，绝不留下半版本
            tmp_dir = tempfile.mkdtemp(
                prefix=f".v{new_version:06d}.tmp-",
                dir=os.path.join(self.data_root, "versions"),
            )
            try:
                manifest_segments: List[Dict[str, Any]] = []
                for seg in base.segments:
                    rows = self._read_csv(seg.path)
                    new_min: Optional[float] = None
                    new_max: Optional[float] = None
                    out_path = os.path.join(tmp_dir, seg.filename)
                    with open(out_path, "w", newline="", encoding="utf-8") as f:
                        writer = csv.DictWriter(f, fieldnames=COLUMNS)
                        writer.writeheader()
                        for row in rows:
                            if row["record_id"] == record_id:
                                row = dict(row)
                                row["vibration"] = repr(new_value)
                            value = float(row["vibration"])
                            new_min = value if new_min is None else min(new_min, value)
                            new_max = value if new_max is None else max(new_max, value)
                            writer.writerow(row)
                    manifest_segments.append(
                        {
                            "name": seg.name,
                            "filename": seg.filename,
                            "min_value": new_min,
                            "max_value": new_max,
                            "record_count": len(rows),
                        }
                    )

                # 模拟失败点：文件已写好但不发布，旧版本保持完好
                if simulate_failure:
                    raise SimulatedFailure(
                        f"已按请求模拟更正失败（记录 {record_id}），未发布新版本"
                    )

                manifest = {
                    "version": new_version,
                    "created_at": None,
                    "base_version": base.version,
                    "correction": {
                        "record_id": record_id,
                        "old_value": old_value,
                        "new_value": new_value,
                        "shift": target_shift,
                        "note": target_note,
                        "simulated_failure": False,
                    },
                    "segments": manifest_segments,
                }
                from datetime import datetime, timezone

                manifest["created_at"] = datetime.now(timezone.utc).isoformat()
                tmp_manifest = os.path.join(tmp_dir, "manifest.json.tmp")
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                os.replace(tmp_manifest, os.path.join(tmp_dir, "manifest.json"))

                # 原子发布目录与指针
                os.replace(tmp_dir, new_dir)
                tmp_current = os.path.join(
                    self.data_root, f".CURRENT.tmp.{os.getpid()}"
                )
                with open(tmp_current, "w", encoding="utf-8") as f:
                    f.write(str(new_version))
                os.replace(tmp_current, os.path.join(self.data_root, "CURRENT"))

                self._snapshot = self._load_snapshot(new_version)
            except BaseException:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        return {
            "version": new_version,
            "record_id": record_id,
            "old_value": old_value,
            "new_value": new_value,
            "segment": target_shift,
        }

    # ------------------------------------------------------------------ 缺失段重建
    def missing_segments(self) -> List[Dict[str, Any]]:
        return self._missing_infos(self._snapshot)

    def _segment_signature(self, manifest: Dict[str, Any]) -> List[Tuple[str, str]]:
        return [(item.get("name"), item.get("filename")) for item in manifest["segments"]]

    def _verify_chain(
        self, ancestor: int, current: int
    ) -> List[Tuple[int, Dict[str, Any]]]:
        """校验 ancestor → current 的更正链完整，返回 [(版本号, manifest), ...]。

        断档（目录/manifest 缺失、版本号或 base_version 不连续、更正记录字段缺失、
        段布局变化）抛 :class:`ChainBroken`，并指出断在哪个版本。
        """
        current_manifest = self._read_manifest(current)
        expected_layout = self._segment_signature(current_manifest)
        chain: List[Tuple[int, Dict[str, Any]]] = []
        for version in range(ancestor + 1, current + 1):
            vdir = self._version_dir(version)
            manifest_path = os.path.join(vdir, "manifest.json")
            if not os.path.isdir(vdir):
                raise ChainBroken(
                    f"更正链断档：缺少版本目录 v{version:06d}（从 v{ancestor} 恢复到 "
                    f"v{current} 需要它）"
                )
            if not self._file_readable(manifest_path):
                raise ChainBroken(
                    f"更正链断档：版本 v{version:06d} 的 manifest.json 缺失或不可读"
                )
            try:
                manifest = self._read_manifest(version)
            except (StoreError, ValueError, KeyError, json.JSONDecodeError) as exc:
                raise ChainBroken(
                    f"更正链断档：版本 v{version:06d} 的 manifest.json 无法解析（{exc}）"
                ) from exc
            if int(manifest.get("base_version", -1)) != version - 1:
                raise ChainBroken(
                    f"更正链断档：v{version:06d} 的 base_version="
                    f"{manifest.get('base_version')!r}，应为 {version - 1}"
                )
            if self._segment_signature(manifest) != expected_layout:
                raise ChainBroken(
                    f"更正链断档：v{version:06d} 的段布局与当前版本不一致"
                )
            correction = manifest.get("correction")
            repair = manifest.get("repair")
            if isinstance(correction, dict):
                if not str(correction.get("record_id", "")).strip():
                    raise ChainBroken(
                        f"更正链断档：v{version:06d} 的 correction 缺少 record_id"
                    )
                try:
                    float(correction["old_value"])
                    float(correction["new_value"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ChainBroken(
                        f"更正链断档：v{version:06d} 的 correction 读数无效"
                    ) from exc
            elif isinstance(repair, dict):
                # 重建版本：同一版本号上的数据内容由祖先版本 + 已验证的更正链确定，
                # 记录其来源以便追溯；其 correctness 已由发布前的逐笔核对保证。
                if int(repair.get("ancestor_version", -1)) < 1:
                    raise ChainBroken(
                        f"更正链断档：v{version:06d} 的 repair 记录缺少有效的祖先版本"
                    )
            else:
                raise ChainBroken(
                    f"更正链断档：v{version:06d} 既无 correction 也无 repair 记录"
                )
            chain.append((version, manifest))
        return chain

    def ancestor_versions(self) -> List[Dict[str, Any]]:
        """列出可作为重建来源的祖先版本（< 当前版本）。"""
        snap = self._snapshot
        out: List[Dict[str, Any]] = []
        versions_root = os.path.join(self.data_root, "versions")
        candidates = []
        for entry in os.listdir(versions_root):
            if entry.startswith("v") and entry[1:].isdigit():
                version = int(entry[1:])
                if 1 <= version < snap.version:
                    candidates.append(version)
        for version in sorted(candidates):
            item: Dict[str, Any] = {
                "version": version,
                "created_at": None,
                "correction": None,
                "manifest_readable": False,
                "segments_readable": False,
                "chain_intact": False,
                "chain_error": None,
            }
            try:
                manifest = self._read_manifest(version)
                item["manifest_readable"] = True
                item["created_at"] = manifest.get("created_at")
                item["correction"] = manifest.get("correction")
                item["segments_readable"] = all(
                    self._file_readable(os.path.join(self._version_dir(version), seg.filename))
                    for seg in snap.segments
                )
                try:
                    # 祖先自身不在回放链中，只需校验其直接后一版到当前版本
                    self._verify_chain(version + 1, snap.version)
                    if version + 1 <= snap.version:
                        self._read_manifest(version)
                    item["chain_intact"] = True
                except ChainBroken as exc:
                    item["chain_error"] = str(exc)
            except (StoreError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                item["chain_error"] = f"v{version:06d} 的 manifest 无法读取（{exc}）"
            out.append(item)
        return out

    def _rebuild_missing_rows(
        self, ancestor: int, missing_names: List[str]
    ) -> Tuple[Dict[str, List[Dict[str, str]]], Dict[str, Any]]:
        """用祖先 CSV + 之后每次更正的 old/new 值重建缺失段，并逐笔核对。"""
        snap = self._snapshot
        ancestor_manifest = self._read_manifest(ancestor)
        ancestor_segments = {
            item["name"]: item for item in ancestor_manifest["segments"]
        }
        current_names = {seg.name for seg in snap.segments}
        if not set(missing_names).issubset(current_names):
            unknown = sorted(set(missing_names) - current_names)
            raise RepairError(f"未知段：{'、'.join(unknown)}")

        rows_by_segment: Dict[str, List[Dict[str, str]]] = {}
        for name in missing_names:
            item = ancestor_segments.get(name)
            if item is None:
                raise ChainBroken(
                    f"更正链断档：祖先版本 v{ancestor} 中没有段 {name}"
                )
            path = os.path.join(self._version_dir(ancestor), item["filename"])
            if not self._file_readable(path):
                raise ChainBroken(
                    f"更正链断档：祖先版本 v{ancestor} 的段 {name}（{item['filename']}）"
                    f"文件缺失或不可读"
                )
            try:
                rows_by_segment[name] = self._read_csv(path)
            except (OSError, csv.Error, UnicodeDecodeError) as exc:
                raise ChainBroken(
                    f"更正链断档：祖先版本 v{ancestor} 的段 {name} CSV 无法解析（{exc}）"
                ) from exc

        chain = self._verify_chain(ancestor, snap.version)
        applied: List[Dict[str, Any]] = []
        for version, manifest in chain:
            correction = manifest.get("correction")
            if not isinstance(correction, dict):
                # 中间的重建版本不改变数据内容，直接沿用已重建的内容
                continue
            record_id = str(correction["record_id"]).strip()
            old_value = float(correction["old_value"])
            new_value = float(correction["new_value"])
            shift = correction.get("shift")
            target_segment: Optional[str] = None
            for name, rows in rows_by_segment.items():
                if any(row["record_id"] == record_id for row in rows):
                    target_segment = name
                    break
            if shift:
                if target_segment is not None and str(shift) != target_segment:
                    raise VerificationError(
                        f"核对不符：v{version:06d} 更正 {record_id} 标注班次 {shift}，"
                        f"但重建后该记录位于 {target_segment}"
                    )
                if target_segment is None:
                    target_segment = str(shift)
            if target_segment is None or target_segment not in rows_by_segment:
                # 该次更正影响的是未缺失段：对重建内容无影响，但仍逐笔核对台账
                self._verify_old_value_against_version(
                    version, record_id, old_value, target_segment
                )
                continue
            rows = rows_by_segment[target_segment]
            row = next((r for r in rows if r["record_id"] == record_id), None)
            if row is None:
                raise VerificationError(
                    f"核对不符：v{version:06d} 更正记录 {record_id} 在重建的段 "
                    f"{target_segment} 中找不到"
                )
            rebuilt_value = float(row["vibration"])
            if not math.isclose(rebuilt_value, old_value, rel_tol=0.0, abs_tol=1e-9):
                raise VerificationError(
                    f"核对不符：v{version:06d} 更正前读数 old_value={old_value}，"
                    f"但重建得到 {rebuilt_value}（记录 {record_id}）"
                )
            # 再与"更正发生前那一版"的实际 CSV 核对一次，确保台账与旧版读数一致
            self._verify_old_value_against_version(
                version, record_id, old_value, target_segment
            )
            row = dict(row)
            row["vibration"] = repr(new_value)
            index = next(i for i, r in enumerate(rows) if r["record_id"] == record_id)
            rows[index] = row
            applied.append(
                {
                    "version": version,
                    "record_id": record_id,
                    "shift": target_segment,
                    "old_value": old_value,
                    "new_value": new_value,
                }
            )

        # 逐项核对：行数与极值须与当前清单一致
        details: Dict[str, Any] = {"applied_corrections": applied, "checks": []}
        for seg in snap.segments:
            if seg.name not in rows_by_segment:
                continue
            rows = rows_by_segment[seg.name]
            values = [float(r["vibration"]) for r in rows]
            rebuilt_min = min(values) if values else None
            rebuilt_max = max(values) if values else None
            checks = [
                ("record_count", len(rows), seg.record_count),
                ("min_value", rebuilt_min, seg.min_value),
                ("max_value", rebuilt_max, seg.max_value),
            ]
            for label, rebuilt, expected in checks:
                if label == "record_count":
                    ok = rebuilt == expected
                else:
                    ok = rebuilt is not None and math.isclose(
                        float(rebuilt), float(expected), rel_tol=0.0, abs_tol=1e-9
                    )
                details["checks"].append(
                    {
                        "segment": seg.name,
                        "field": label,
                        "rebuilt": rebuilt,
                        "expected": expected,
                        "ok": ok,
                    }
                )
                if not ok:
                    raise VerificationError(
                        f"核对不符：重建段 {seg.name} 的 {label}={rebuilt}，"
                        f"当前清单为 {expected}（行数/极值须与当前清单一致）"
                    )
        return rows_by_segment, details

    def _verify_old_value_against_version(
        self, version: int, record_id: str, old_value: float, segment_name: Optional[str]
    ) -> None:
        """用更正发生前那一版（v{version-1}）的 CSV 核对台账中的 old_value。

        若该版本或对应段文件不可读，则跳过（回放本身已用重建值核对）。
        """
        actual: Optional[float] = None
        try:
            manifest = self._read_manifest(version - 1)
            items = manifest["segments"]
            if segment_name is not None:
                items = [s for s in items if s["name"] == segment_name]
            for item in items:
                path = os.path.join(self._version_dir(version - 1), item["filename"])
                if not self._file_readable(path):
                    continue
                rows = self._read_csv(path)
                row = next((r for r in rows if r["record_id"] == record_id), None)
                if row is None:
                    continue
                actual = float(row["vibration"])
                break
        except (OSError, KeyError, ValueError, csv.Error):
            # 上一版对应文件不可读/格式异常：回放本身已用重建值核对，这里跳过
            return
        if actual is not None and not math.isclose(
            actual, old_value, rel_tol=0.0, abs_tol=1e-9
        ):
            raise VerificationError(
                f"核对不符：v{version:06d} 台账记录的更正前读数 old_value={old_value}，"
                f"与 v{version - 1:06d} 实际 CSV 中的 {actual} 不一致（记录 {record_id}）"
            )

    def repair_missing(
        self,
        ancestor_version: Any,
        segments: Optional[List[str]] = None,
        simulate_write_failure: bool = False,
    ) -> Dict[str, Any]:
        """把缺失的段从祖先版本按更正链重建，写入并发布为新版本。

        任何一步失败（断档/核对不符/写入失败）都不改动 CURRENT 与现有版本目录。
        """
        try:
            ancestor = int(ancestor_version)
        except (TypeError, ValueError) as exc:
            raise RepairError(f"祖先版本号无效：{ancestor_version!r}") from exc

        with self._lock:
            base = self._snapshot
            missing = self._missing_infos(base)
            if not missing:
                raise RepairNotNeeded("当前版本没有缺失段，无需重建")
            missing_names = [item["name"] for item in missing]
            if segments is None:
                targets = list(missing_names)
            else:
                targets = []
                for name in segments:
                    name = str(name)
                    if name not in targets:
                        targets.append(name)
                if not targets:
                    raise RepairError("请至少选择一个要重建的段")
                not_missing = [n for n in targets if n not in missing_names]
                if not_missing:
                    raise RepairError(
                        f"段 {'、'.join(not_missing)} 当前并未缺失，无法作为重建目标"
                    )
                uncovered = [n for n in missing_names if n not in targets]
                if uncovered:
                    # 发布一个完整新版本需要当前版本所有段都可读，缺一个都不行
                    raise RepairError(
                        f"还有缺失段未选择：{'、'.join(uncovered)}；"
                        f"必须一并重建全部缺失段（{'、'.join(missing_names)}）"
                    )

            if ancestor < 1 or ancestor >= base.version:
                raise RepairError(
                    f"祖先版本必须介于 1 和 {base.version - 1} 之间，收到 v{ancestor}"
                )
            if not self._file_readable(
                os.path.join(self._version_dir(ancestor), "manifest.json")
            ):
                raise ChainBroken(f"更正链断档：祖先版本 v{ancestor} 的 manifest 缺失或不可读")

            if simulate_write_failure:
                # 模拟写入失败：输入合法，但把"写盘"这一步按请求失败，不发布
                raise RepairWriteFailed(
                    "已按请求模拟写入失败，未发布重建版本，原状态保持不变"
                )

            try:
                rebuilt_rows, details = self._rebuild_missing_rows(ancestor, targets)
            except RepairError:
                raise
            except (StoreError, OSError) as exc:
                raise ChainBroken(f"更正链断档：无法读取祖先版本 v{ancestor}（{exc}）") from exc

            new_version = self._next_version()
            new_dir = self._version_dir(new_version)
            versions_root = os.path.join(self.data_root, "versions")
            try:
                tmp_dir = tempfile.mkdtemp(
                    prefix=f".v{new_version:06d}.tmp-", dir=versions_root
                )
            except OSError as exc:
                raise RepairWriteFailed(f"无法创建重建临时目录：{exc}") from exc

            try:
                manifest_segments: List[Dict[str, Any]] = []
                for seg in base.segments:
                    out_path = os.path.join(tmp_dir, seg.filename)
                    if seg.name in rebuilt_rows:
                        with open(out_path, "w", newline="", encoding="utf-8") as f:
                            writer = csv.DictWriter(f, fieldnames=COLUMNS)
                            writer.writeheader()
                            for row in rebuilt_rows[seg.name]:
                                writer.writerow(row)
                    else:
                        shutil.copy2(seg.path, out_path)
                    # 副本段使用当前清单中的范围；重建段以重建后 CSV 的实际极值为准
                    # （发布前已核对与当前清单一致，这里按实际内容再写一次）
                    if seg.name in rebuilt_rows:
                        values = [float(r["vibration"]) for r in rebuilt_rows[seg.name]]
                        manifest_segments.append(
                            {
                                "name": seg.name,
                                "filename": seg.filename,
                                "min_value": min(values) if values else None,
                                "max_value": max(values) if values else None,
                                "record_count": len(rebuilt_rows[seg.name]),
                            }
                        )
                    else:
                        manifest_segments.append(
                            {
                                "name": seg.name,
                                "filename": seg.filename,
                                "min_value": seg.min_value,
                                "max_value": seg.max_value,
                                "record_count": seg.record_count,
                            }
                        )

                manifest = {
                    "version": new_version,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "base_version": base.version,
                    "repair": {
                        "ancestor_version": ancestor,
                        "segments": targets,
                        "verified_corrections": details["applied_corrections"],
                        "checks": details["checks"],
                    },
                    "segments": manifest_segments,
                }
                tmp_manifest = os.path.join(tmp_dir, "manifest.json.tmp")
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                os.replace(tmp_manifest, os.path.join(tmp_dir, "manifest.json"))

                os.replace(tmp_dir, new_dir)
                tmp_current = os.path.join(
                    self.data_root, f".CURRENT.tmp.{os.getpid()}"
                )
                with open(tmp_current, "w", encoding="utf-8") as f:
                    f.write(str(new_version))
                os.replace(tmp_current, os.path.join(self.data_root, "CURRENT"))
                self._snapshot = self._load_snapshot(new_version)
            except RepairError:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
            except (OSError, csv.Error) as exc:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise RepairWriteFailed(
                    f"重建结果写入失败：{exc}；未发布新版本，原状态保持不变"
                ) from exc
            except BaseException:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        return {
            "version": new_version,
            "base_version": base.version,
            "ancestor_version": ancestor,
            "repaired_segments": targets,
            "verified_corrections": details["applied_corrections"],
            "checks": details["checks"],
        }
