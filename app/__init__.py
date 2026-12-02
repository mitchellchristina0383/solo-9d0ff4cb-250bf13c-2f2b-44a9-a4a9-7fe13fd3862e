"""Flask 应用工厂与 HTTP 路由。

页面服务与 JSON API 共用同一个 :class:`~app.store.SnapshotStore` 实例。
"""
from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from .store import (
    InvalidVibration,
    MissingSegment,
    RecordNotFound,
    RepairError,
    SimulatedFailure,
    SnapshotStore,
    StoreError,
)


def create_app(data_root: str | None = None) -> Flask:
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(
        __name__,
        template_folder=os.path.join(base_dir, "templates"),
        static_folder=os.path.join(base_dir, "static"),
    )
    data_root = data_root or os.environ.get(
        "VIBRATION_DATA_ROOT", os.path.join(os.getcwd(), "data")
    )
    store = SnapshotStore(data_root)
    app.extensions["vibration_store"] = store

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/api/segments")
    def api_segments():
        """返回当前版本的全部段及其当前 min/max，并标出缺失（无法读取）的段。"""
        snap = store.current()
        missing = {m["filename"] for m in store.missing_segments()}
        return jsonify(
            {
                "version": snap.version,
                "missing_segments": store.missing_segments(),
                "segments": [
                    {
                        "name": s.name,
                        "filename": s.filename,
                        "min_value": s.min_value,
                        "max_value": s.max_value,
                        "record_count": s.record_count,
                        "path": s.path,
                        "missing": s.filename in missing,
                    }
                    for s in snap.segments
                ],
            }
        )

    @app.get("/api/query")
    def api_query():
        try:
            low = float(request.args.get("low", ""))
            high = float(request.args.get("high", ""))
        except (TypeError, ValueError):
            return jsonify({"error": "区间上下限必须是数字"}), 400
        try:
            result = store.query(low, high)
        except MissingSegment as exc:
            return (
                jsonify(
                    {
                        "error": str(exc),
                        "kind": "missing_segment",
                        "version": exc.version,
                        "missing_segments": exc.segments,
                    }
                ),
                409,
            )
        except StoreError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(
            {
                "version": result.version,
                "low": result.low,
                "high": result.high,
                "hits": result.hits,
                "opened_files": result.opened_files,
                "skipped_segments": result.skipped_segments,
                "considered_segments": result.considered_segments,
            }
        )

    @app.get("/api/records/<record_id>")
    def api_record(record_id: str):
        try:
            record = store.get_record(record_id)
        except MissingSegment as exc:
            return (
                jsonify(
                    {
                        "error": str(exc),
                        "kind": "missing_segment",
                        "version": exc.version,
                        "missing_segments": exc.segments,
                    }
                ),
                409,
            )
        if record is None:
            return jsonify({"error": f"找不到记录 {record_id}"}), 404
        return jsonify({"version": store.current().version, "record": record})

    @app.get("/api/repair/candidates")
    def api_repair_candidates():
        """列出当前版本缺失段与可选的祖先重建来源。"""
        snap = store.current()
        return jsonify(
            {
                "version": snap.version,
                "missing_segments": store.missing_segments(),
                "ancestors": store.ancestor_versions(),
            }
        )

    @app.post("/api/repair")
    def api_repair():
        """按祖先版本 + 更正链重建缺失段，成功发布新版本。"""
        payload = request.get_json(silent=True) or {}
        ancestor = payload.get("ancestor_version")
        segments = payload.get("segments")
        if not isinstance(segments, list):
            segments = None
        simulate_write_failure = bool(payload.get("simulate_write_failure", False))
        try:
            result = store.repair_missing(
                ancestor, segments=segments, simulate_write_failure=simulate_write_failure
            )
        except MissingSegment as exc:
            return (
                jsonify(
                    {
                        "error": str(exc),
                        "kind": "missing_segment",
                        "missing_segments": exc.segments,
                    }
                ),
                409,
            )
        except RepairError as exc:
            status = 409 if exc.kind == "repair_not_needed" else 400
            return (
                jsonify(
                    {
                        "error": str(exc),
                        "kind": exc.kind,
                        "version": store.current().version,
                    }
                ),
                status,
            )
        except StoreError as exc:
            return jsonify({"error": str(exc), "kind": "store_error"}), 400
        return jsonify(result)

    @app.post("/api/correct")
    def api_correct():
        payload = request.get_json(silent=True) or {}
        record_id = payload.get("record_id", "")
        new_value = payload.get("new_value")
        simulate_failure = bool(payload.get("simulate_failure", False))
        try:
            result = store.correct(record_id, new_value, simulate_failure)
        except InvalidVibration as exc:
            return jsonify({"error": str(exc), "kind": "invalid_vibration"}), 400
        except RecordNotFound as exc:
            return jsonify({"error": str(exc), "kind": "record_not_found"}), 404
        except MissingSegment as exc:
            return (
                jsonify(
                    {
                        "error": str(exc),
                        "kind": "missing_segment",
                        "missing_segments": exc.segments,
                    }
                ),
                409,
            )
        except SimulatedFailure as exc:
            # 模拟失败按 500 返回，语义上代表"更正未生效"
            return jsonify({"error": str(exc), "kind": "simulated_failure"}), 500
        except StoreError as exc:
            return jsonify({"error": str(exc), "kind": "store_error"}), 400
        return jsonify(result)

    return app
