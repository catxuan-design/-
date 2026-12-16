from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import cv2
from flask import Flask, jsonify, request, send_file, send_from_directory
from PIL import Image
from werkzeug.serving import make_server


APP_TITLE = "视频关键帧预览工具"
VIDEO_TYPES = {".mp4", ".avi", ".mov", ".mkv", ".wmv", ".flv", ".m4v", ".3gp", ".webm", ".mpg", ".mpeg", ".ts", ".mts", ".m2ts"}
GRID_OPTIONS = {
    "3x3": {"total_frames": 9, "rows": 3, "cols": 3},
    "4x4": {"total_frames": 16, "rows": 4, "cols": 4},
    "5x5": {"total_frames": 25, "rows": 5, "cols": 5},
    "6x6": {"total_frames": 36, "rows": 6, "cols": 6},
    "7x7": {"total_frames": 49, "rows": 7, "cols": 7},
    "8x8": {"total_frames": 64, "rows": 8, "cols": 8},
}
RESOLUTION_OPTIONS = {
    "270": "270像素 (低)", "320": "320像素 (低)", "480": "480像素 (中)",
    "720": "720像素 (高)", "960": "960像素 (超高)", "1024": "1024像素 (超清)",
}


class ToolState:
    def __init__(self, session_id):
        self.session_id = session_id
        self.lock = threading.RLock()
        self.queue = []
        self.logs = []
        self.processing = False
        self.progress_text = "就绪"
        self.progress_value = 0
        self.first_frame_ready = False
        self.worker = None

    def log(self, message, level="info"):
        entry = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "level": level,
            "message": str(message),
        }
        with self.lock:
            self.logs.append(entry)
            if len(self.logs) > 1000:
                self.logs = self.logs[-1000:]

    def public_state(self):
        with self.lock:
            return {
                "sessionId": self.session_id,
                "queue": [dict(item) for item in self.queue],
                "logs": list(self.logs),
                "processing": self.processing,
                "progressText": self.progress_text,
                "progressValue": self.progress_value,
                "firstFrameReady": self.first_frame_ready,
            }

    def _collect_paths(self, paths):
        valid = []
        for raw in paths:
            path = Path(str(raw).strip().strip('"'))
            if path.is_file():
                if path.suffix.lower() in VIDEO_TYPES:
                    valid.append(str(path.resolve()))
                else:
                    self.log("跳过非视频文件: {}".format(path.name), "warning")
            elif path.is_dir():
                self.log("处理文件夹: {}".format(path.name), "info")
                try:
                    for child in path.rglob("*"):
                        if child.is_file() and child.suffix.lower() in VIDEO_TYPES:
                            valid.append(str(child.resolve()))
                            self.log("添加文件: {}".format(child.name), "info")
                except OSError as exc:
                    self.log("读取文件夹失败: {}".format(exc), "error")
            else:
                self.log("跳过无效路径: {}".format(path), "error")
        return valid

    def add_paths(self, paths, grid_type="5x5", resolution="320", output_dir=""):
        grid_type = grid_type if grid_type in GRID_OPTIONS else "5x5"
        resolution = resolution if resolution in RESOLUTION_OPTIONS else "320"
        valid = self._collect_paths(paths)
        with self.lock:
            existing = {os.path.normcase(os.path.abspath(item["path"])) for item in self.queue}
            for file_path in valid:
                normalized = os.path.normcase(os.path.abspath(file_path))
                if normalized in existing:
                    self.log("已在队列中，跳过: {}".format(Path(file_path).name), "warning")
                    continue
                existing.add(normalized)
                info = GRID_OPTIONS[grid_type]
                self.queue.append({
                    "id": uuid.uuid4().hex,
                    "path": file_path,
                    "name": Path(file_path).name,
                    "status": "等待",
                    "progress": "0%",
                    "gridType": "{}×{}".format(info["rows"], info["cols"]),
                    "gridKey": grid_type,
                    "resolution": resolution,
                    "resolutionLabel": RESOLUTION_OPTIONS[resolution].split()[0],
                    "outputDir": output_dir if output_dir != "custom" else "",
                    "gridPath": "",
                })
        self.start_processing()
        return self.public_state()

    def start_processing(self):
        with self.lock:
            if self.processing or not any(item["status"] not in ("完成", "失败") for item in self.queue):
                return
            self.processing = True
            self.worker = threading.Thread(target=self._process_queue, name="keyframe-worker", daemon=True)
            self.worker.start()

    def _process_queue(self):
        started = time.time()
        while True:
            with self.lock:
                current = next((item for item in self.queue if item["status"] not in ("完成", "失败")), None)
                if current is None:
                    self.processing = False
                    self.progress_value = 100
                    self.progress_text = "处理完成 (总耗时: {:.2f}秒)".format(time.time() - started)
                    return
                current["status"] = "处理中"
                current["progress"] = "处理中..."
                self.progress_text = "正在处理: {} ({}, {})".format(current["name"], current["gridType"], current["resolution"])
            self.log("开始处理: {}，宫格类型: {}，分辨率: {}像素".format(current["name"], current["gridType"], current["resolution"]))
            file_started = time.time()
            try:
                grid_path = self.generate_grid(current)
                with self.lock:
                    current["status"] = "完成"
                    current["progress"] = "100%"
                    current["gridPath"] = str(grid_path)
                self.log("处理完成: {} (耗时: {:.2f}秒)".format(current["name"], time.time() - file_started), "success")
            except Exception as exc:
                with self.lock:
                    current["status"] = "失败"
                    current["progress"] = "错误"
                self.log("处理失败: {}: {}".format(current["name"], exc), "error")

    def generate_grid(self, item):
        video_path = Path(item["path"])
        if not video_path.exists():
            raise FileNotFoundError("文件不存在: {}".format(video_path))
        config = GRID_OPTIONS[item["gridKey"]]
        max_size = int(item["resolution"])
        rows, cols, total = config["rows"], config["cols"], config["total_frames"]
        cell_width = cell_height = max_size + 20
        grid_width, grid_height = cols * cell_width, rows * cell_height
        self.log("开始生成 {}×{} 宫格图，共需 {} 张关键帧".format(rows, cols, total))
        self.log("单个图像容器尺寸: {}x{} 像素".format(cell_width, cell_height))
        self.log("最大输出分辨率: {} 像素".format(max_size))
        canvas = Image.new("RGB", (grid_width, grid_height), (255, 255, 255))
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            canvas.close()
            raise RuntimeError("无法打开视频文件")
        try:
            total_video_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            fps = float(cap.get(cv2.CAP_PROP_FPS))
            if total_video_frames <= 0 or not math.isfinite(fps) or fps <= 0:
                raise RuntimeError("无法获取有效的视频帧数或帧率")
            duration = total_video_frames / fps
            for index in range(total):
                timestamp = (index + 1) * duration / (total + 1)
                frame_number = min(total_video_frames - 1, int(timestamp * fps))
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
                ok, frame = cap.read()
                if not ok:
                    raise RuntimeError("无法读取第 {} 帧".format(frame_number))
                height, width = frame.shape[:2]
                scale = min(max_size / width, max_size / height, 1.0)
                new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
                if new_size != (width, height):
                    frame = cv2.resize(frame, new_size, interpolation=cv2.INTER_AREA)
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                image = Image.fromarray(rgb)
                x = (index % cols) * cell_width + (cell_width - image.width) // 2
                y = (index // cols) * cell_height + (cell_height - image.height) // 2
                canvas.paste(image, (x, y))
                image.close()
                percent = int((index + 1) * 100 / total)
                with self.lock:
                    item["progress"] = "{}%".format(percent)
                    self.progress_value = percent
            self.log("成功提取并排版 {} 个关键帧".format(total))
        finally:
            cap.release()
        output_dir = Path(item["outputDir"]) if item["outputDir"] else video_path.parent
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log("无法创建输出目录: {}，将使用原视频目录".format(exc), "warning")
            output_dir = video_path.parent
        grid_path = output_dir / "{}_keyframes_{}x{}_{}p.jpg".format(video_path.stem, rows, cols, max_size)
        temp_path = grid_path.with_name(".{}.tmp".format(grid_path.name))
        try:
            canvas.save(str(temp_path), format="JPEG", quality=92, optimize=True, subsampling=1)
            os.replace(str(temp_path), str(grid_path))
            self.log("宫格图生成成功: {}".format(grid_path), "success")
            self.log("宫格图尺寸: {}x{} 像素".format(grid_width, grid_height))
            return grid_path
        finally:
            canvas.close()
            try:
                temp_path.unlink()
            except OSError:
                pass

    def completed_previews(self, search=""):
        needle = search.strip().casefold()
        rows = []
        with self.lock:
            items = list(self.queue)
        for item in items:
            path = Path(item.get("gridPath") or "")
            if path.is_file() and (not needle or needle in (path.name + " " + str(path)).casefold()):
                stat = path.stat()
                rows.append({
                    "id": item["id"], "name": path.name, "path": str(path),
                    "size": "{:.2f} KB".format(stat.st_size / 1024),
                    "date": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                })
        return rows

    def item_by_id(self, item_id):
        with self.lock:
            return next((item for item in self.queue if item["id"] == item_id), None)

    def related_video(self, grid_path):
        grid = Path(grid_path)
        match = re.match(r"(.+)_keyframes_.*", grid.stem)
        if not match:
            return None
        base = match.group(1)
        for extension in VIDEO_TYPES:
            candidate = grid.parent / (base + extension)
            if candidate.exists():
                return candidate
        return None

    def delete(self, item_id, mode):
        item = self.item_by_id(item_id)
        if not item:
            raise ValueError("未找到预览项")
        grid = Path(item.get("gridPath") or "")
        video = self.related_video(grid) or Path(item["path"])
        deleted = []
        if mode in ("grid", "both") and grid.is_file():
            grid.unlink()
            deleted.append(str(grid))
            item["gridPath"] = ""
            self.log("已删除宫格文件: {}".format(grid), "success")
        if mode in ("video", "both") and video.is_file():
            video.unlink()
            deleted.append(str(video))
            self.log("已删除视频文件: {}".format(video), "success")
        return deleted


class DesktopBridge:
    def __init__(self):
        self._window = None
        self._drop_handler = None

    @staticmethod
    def dropped_paths(event):
        files = (event or {}).get("dataTransfer", {}).get("files", [])
        return [
            item.get("pywebviewFullPath")
            for item in files
            if item.get("pywebviewFullPath")
        ]

    def bind_native_drop(self):
        """使用 pywebview 的原生 Drop 事件取得 WebView2 不向普通 JS 暴露的绝对路径。"""
        from webview.dom import DOMEventHandler

        if not self._window:
            return

        def on_drop(event):
            paths = self.dropped_paths(event)
            if paths:
                self._window.evaluate_js("window.handleNativeDrop({});".format(json.dumps(paths, ensure_ascii=False)))

        self._drop_handler = DOMEventHandler(on_drop, prevent_default=True)
        self._window.dom.body.on("drop", self._drop_handler)
        self._window.evaluate_js("window.__nativeDropReady = true;")

    def choose_videos(self):
        import webview
        if not self._window:
            return []
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=True,
            file_types=("视频文件 (*.mp4;*.avi;*.mov;*.mkv;*.wmv;*.flv;*.m4v;*.3gp;*.webm;*.mpg;*.mpeg;*.ts;*.mts;*.m2ts)", "所有文件 (*.*)"),
        )
        return list(result or [])

    def choose_output(self):
        import webview
        if not self._window:
            return ""
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        return (list(result or [""]) or [""])[0]


def create_app(session_id=None, state=None):
    static_dir = Path(__file__).resolve().parent / "static"
    app = Flask(__name__, static_folder=None)
    state = state or ToolState(session_id or str(uuid.uuid4()))

    @app.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/")
    def index():
        return send_from_directory(str(static_dir), "index.html")

    @app.route("/static/<path:name>")
    def static_file(name):
        if name == "app_icon_64.png":
            asset = Path(__file__).resolve().parents[1] / "assets" / name
            if asset.is_file():
                return send_file(str(asset), mimetype="image/png")
        return send_from_directory(str(static_dir), name)

    @app.route("/health")
    def health():
        return jsonify(ok=True, sessionId=state.session_id)

    @app.route("/ready")
    def ready():
        return jsonify(ready=True, sessionId=state.session_id, firstFrameReady=state.first_frame_ready)

    @app.route("/api/first-frame", methods=["POST"])
    def first_frame():
        payload = request.get_json(silent=True) or {}
        if payload.get("sessionId") != state.session_id:
            return jsonify(ok=False, error="Session 不匹配"), 409
        state.first_frame_ready = True
        return jsonify(ok=True, sessionId=state.session_id)

    @app.route("/api/state")
    def api_state():
        return jsonify(state.public_state())

    @app.route("/api/add", methods=["POST"])
    def api_add():
        try:
            payload = request.get_json(force=True) or {}
            return jsonify(ok=True, state=state.add_paths(payload.get("paths", []), payload.get("gridType", "5x5"), payload.get("resolution", "320"), payload.get("outputDir", "")))
        except Exception as exc:
            return jsonify(ok=False, error=str(exc)), 400

    @app.route("/api/start", methods=["POST"])
    def api_start():
        state.start_processing()
        return jsonify(ok=True, state=state.public_state())

    @app.route("/api/previews")
    def api_previews():
        return jsonify(ok=True, items=state.completed_previews(request.args.get("q", "")))

    @app.route("/api/preview/<item_id>")
    def api_preview(item_id):
        item = state.item_by_id(item_id)
        path = Path(item.get("gridPath") or "") if item else None
        if not path or not path.is_file():
            return jsonify(ok=False, error="预览文件不存在"), 404
        return send_file(str(path), mimetype="image/jpeg", conditional=False)

    @app.route("/api/delete", methods=["POST"])
    def api_delete():
        try:
            payload = request.get_json(force=True) or {}
            return jsonify(ok=True, deleted=state.delete(payload.get("id", ""), payload.get("mode", "grid")))
        except Exception as exc:
            return jsonify(ok=False, error=str(exc)), 400

    return app, state


class LocalServer:
    def __init__(self):
        self.app, self.state = create_app()
        self.server = make_server("127.0.0.1", 0, self.app, threaded=True)
        self.port = int(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, name="webui-server", daemon=True)

    @property
    def url(self):
        return "http://127.0.0.1:{}/".format(self.port)

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.thread.join(timeout=5)


def main():
    import webview
    server = LocalServer()
    bridge = DesktopBridge()
    server.start()
    session_file = os.environ.get("APP_SESSION_FILE", "").strip()
    if session_file:
        path = Path(session_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sessionId": server.state.session_id, "port": server.port, "pid": os.getpid()}), encoding="utf-8")
    window = webview.create_window(APP_TITLE, server.url, js_api=bridge, width=900, height=800, min_size=(900, 800), background_color="#f0f0f0")
    bridge._window = window
    window.events.loaded += bridge.bind_native_drop
    try:
        webview.start(debug=False)
    finally:
        server.stop()
        if session_file:
            try:
                Path(session_file).unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()
