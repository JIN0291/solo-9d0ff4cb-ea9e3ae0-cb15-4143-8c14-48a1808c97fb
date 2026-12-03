"""Flask 渲染页与 JSON API。

路由：
- ``GET  /``                 上传与进度页面；
- ``POST /api/batches``      一次 multipart 提交两批 ZIP（字段 batch_a / batch_b，均可缺省）；
                             受理为原子单元：先全量文件名检查，再逐槽流式暂存写盘，
                             全部完整落盘后才一起登记进批次列表并派给工位；
                             任一槽位文件名有误（400）或写盘失败（500）时整单拒绝、
                             不留批次记录并清掉本次暂存文件；
- ``GET  /api/jobs``         全部批次状态（轮询）；
- ``GET  /api/jobs/<id>``    单个批次状态；
- ``GET  /api/jobs/<id>/sheet``  下载/预览该批样张 PNG（``?dl=1`` 强制附件下载）；
- ``GET  /api/health``       健康检查与工位占用。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_file

from .jobs import JobManager


def create_app(data_dir: str | Path | None = None,
               stations: int | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024))
    )

    data_dir = data_dir or os.environ.get("DATA_DIR", str(Path.cwd() / "data"))
    stations = stations or int(os.environ.get("STATIONS", "2"))
    manager = JobManager(data_dir=data_dir, stations=stations)
    app.extensions["job_manager"] = manager

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/api/health")
    def health() -> Any:
        return jsonify(
            ok=True,
            stations=manager.pool.stations,
            active=manager.pool.active_count(),
            queued=manager.pool.queue_size(),
            peak_active=manager.pool.peak_active,
        )

    @app.get("/api/jobs")
    def list_jobs() -> Any:
        return jsonify(jobs=[job.to_dict() for job in manager.list_jobs()])

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id: str) -> Any:
        job = manager.get(job_id)
        if job is None:
            return jsonify(error="批次不存在"), 404
        return jsonify(job.to_dict())

    @app.post("/api/batches")
    def submit_batches() -> Any:
        # 一次提交是一个原子受理单元：任一槽位不合格则整单拒绝，
        # 绝不能出现“A 已占工位开跑、B 报错”的部分受理。
        uploads: dict[str, Any] = {}
        names: dict[str, str] = {}
        for slot, field in (("a", "batch_a"), ("b", "batch_b")):
            upload = request.files.get(field)
            if upload is None or not upload.filename:
                continue
            # 原始名只用于展示与下载命名，去掉任何路径成分。
            original_name = Path(upload.filename).name or f"batch-{slot}.zip"
            uploads[slot] = upload
            names[slot] = original_name

        if not uploads:
            return jsonify(error="请至少选择一个批次 ZIP 后再提交"), 400

        # 阶段 1：全部槽位先做文件名检查，任一有误立即整单拒绝（尚未触碰磁盘）。
        for slot, original_name in names.items():
            if not original_name.lower().endswith(".zip"):
                return jsonify(
                    error=(
                        f"批次{slot.upper()} 的文件「{original_name}」不是 .zip，"
                        "本次提交未受理；请改成 .zip 后两槽一起重新提交"
                    ),
                    slot=slot,
                    reason="bad_extension",
                ), 400

        # 阶段 2：逐槽流式暂存（分块写盘 + fsync），不登记、不派工、不持全局锁，
        # 因此暂存大包期间其它请求仍可提交并查看进度，已受理批次照常运行。
        staged: dict[str, Any] = {}
        for slot, upload in uploads.items():
            job = None
            try:
                job = manager.stage_job(names[slot], slot=slot)
                manager.stream_upload(upload, job)
            except OSError as exc:
                # 本槽建目录或写盘失败：回滚本次全部暂存目录（含本槽已建部分），
                # 批次列表不留记录。
                rollback = list(staged.values())
                if job is not None:
                    rollback.append(job)
                manager.discard_staged(rollback)
                return jsonify(
                    error=(
                        f"批次{slot.upper()} 的文件「{names[slot]}」写盘失败："
                        f"{type(exc).__name__}: {exc}；本次提交未受理，已清掉暂存文件，"
                        "请检查磁盘空间与权限后重新提交"
                    ),
                    slot=slot,
                    reason="write_failed",
                ), 500
            staged[slot] = job

        # 阶段 3：所选 ZIP 全部通过文件名检查并完整存盘后，
        # 一起登记进批次列表并交给工位（受理后内容损坏仍按单批规则单独报错）。
        manager.accept_jobs(list(staged.values()))
        return jsonify(jobs={
            slot: {"id": job.id, "name": job.original_name, "slot": slot}
            for slot, job in staged.items()
        }), 201

    @app.get("/api/jobs/<job_id>/sheet")
    def download_sheet(job_id: str) -> Any:
        job = manager.get(job_id)
        if job is None:
            return jsonify(error="批次不存在"), 404
        if job.status != "done" or not job.sheet_path.is_file():
            return jsonify(error="样张尚未生成或该批未出样张"), 409
        as_attachment = request.args.get("dl") == "1"
        download_name = f"{Path(job.original_name).stem}_缩略样张.png"
        return send_file(
            job.sheet_path,
            mimetype="image/png",
            as_attachment=as_attachment,
            download_name=download_name,
            max_age=0,
        )

    @app.errorhandler(413)
    def too_large(_error: Any) -> Any:
        return jsonify(error="上传文件超过大小限制（默认单请求 2GB）"), 413

    @app.errorhandler(500)
    def internal_error(_error: Any) -> Any:
        # 统一返回 JSON，避免前端拿到默认 HTML 错误页无法提示。
        return jsonify(error="服务器内部错误，请稍后重试或检查服务日志"), 500

    @app.errorhandler(404)
    def not_found(_error: Any) -> Any:
        return jsonify(error="资源不存在"), 404

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        threaded=True,
    )
