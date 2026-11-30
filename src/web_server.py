"""
Máy chủ Web điều hành và giám sát thời gian thực (Flask) cho robot AMR.

Cung cấp:
  * GET  /                 : Giao diện điều hành trung tâm (Dashboard HTML5/TailwindCSS).
  * GET  /video_feed       : Luồng video MJPEG độ trễ thấp có vẽ HUD ArUco.
  * GET  /api/status       : Toàn bộ dữ liệu Telemetry, Vision, FSM ở dạng JSON.
  * GET  /api/stream       : Luồng Server-Sent Events (SSE) đẩy dữ liệu 4 Hz về trình duyệt.
  * POST /api/dispatch     : Lệnh xuất phát tới Trạm 1, 2, 3 (`{"station": 1}`).
  * POST /api/cancel       : Hủy nhiệm vụ hiện tại, đưa xe về IDLE.
  * POST /api/estop        : Kích hoạt hoặc giải phóng Dừng khẩn cấp (`{"active": true/false}`).
  * POST /api/clear_faults : Xóa cờ lỗi kẹt bánh (Stall) và đưa FSM về IDLE.
  * POST /api/confirm_dock : Xác nhận đã bốc/dỡ linh kiện xong tại trạm.
  * POST /api/manual       : Điều khiển tay khi xe đang ở IDLE (`{"left": 45, "right": 45}`).
  * POST /api/shutdown     : Tắt Raspberry Pi 4 an toàn (`sudo poweroff` -> kích hoạt GPIO 26).
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from typing import Generator, Optional

from flask import Flask, Response, jsonify, make_response, render_template, request

import config
from oled_controller import estimate_battery_percent, get_local_ip
from robot_fsm import RobotFSM
from uart_bridge import STM32Bridge
from vision_tracker import VisionTracker

log = logging.getLogger("web")


def _decode_fault_flags(flags: int) -> list[str]:
    names = []
    if flags & config.FLAG_OBSTACLE:
        names.append("OBSTACLE")
    if flags & config.FLAG_STALL_LEFT:
        names.append("STALL_LEFT")
    if flags & config.FLAG_STALL_RIGHT:
        names.append("STALL_RIGHT")
    if flags & config.FLAG_BAT_LOW:
        names.append("BAT_LOW")
    if flags & config.FLAG_BAT_CRITICAL:
        names.append("BAT_CRITICAL")
    if flags & config.FLAG_BAT_ABSENT:
        names.append("BAT_ABSENT")
    if flags & config.FLAG_SONAR_FAULT_L:
        names.append("SONAR_FAULT_L")
    if flags & config.FLAG_SONAR_FAULT_M:
        names.append("SONAR_FAULT_M")
    if flags & config.FLAG_SONAR_FAULT_R:
        names.append("SONAR_FAULT_R")
    if flags & config.FLAG_SHUTDOWN_PENDING:
        names.append("SHUTDOWN_PENDING")
    if flags & config.FLAG_HW_ESTOP:
        names.append("HW_ESTOP")
    return names


LIMITS = {
    "obstacle_stop_mm": config.OBSTACLE_STOP_MM,
    "obstacle_clear_mm": config.OBSTACLE_CLEAR_MM,
    "dock_stop_mm": config.DOCK_STOP_MM,
    "approach_width_px": config.APPROACH_WIDTH_PX,
    "dock_width_px": config.DOCK_WIDTH_PX,
    "ref_frame_width": config.REF_FRAME_WIDTH,
    "mm_per_pulse": round(config.MM_PER_PULSE, 3),
}


def build_snapshot(
    uart: STM32Bridge,
    vision: VisionTracker,
    fsm: RobotFSM,
    events: Optional[list] = None,
) -> dict:
    """Tổng hợp toàn bộ trạng thái hệ thống thành 1 dict JSON."""
    now = time.monotonic()
    tel = uart.get_telemetry()
    if tel is not None:
        tel_dict = tel.to_dict()
        tel_dict["age_s"] = round(now - tel.timestamp, 2)
        tel_dict["bat_v"] = round(tel.bat_mv / 1000.0, 2)
        tel_dict["bat_pct"] = estimate_battery_percent(tel.bat_mv)
        tel_dict["flag_names"] = _decode_fault_flags(tel.flags)
    else:
        tel_dict = {
            "bat_mv": 0,
            "bat_v": 0.0,
            "bat_pct": 0,
            "sonar_mm": [0, 0, 0],
            "enc_total": [0, 0],
            "speed_pps": [0, 0],
            "pwm": [0, 0],
            "flags": 0,
            "flag_names": [],
            "uptime_ms": 0,
            "age_s": None,
            "source": "none",
        }

    return {
        "ip": get_local_ip(),
        "uart": uart.status(),
        "telemetry": tel_dict,
        "vision": vision.status(),
        "fsm": fsm.get_status_dict(),
        "limits": LIMITS,
        "events": events if events is not None else [],
    }


def create_web_app(
    uart: STM32Bridge,
    vision: VisionTracker,
    fsm: RobotFSM,
    stop_event: Optional[threading.Event] = None,
) -> Flask:
    app = Flask(__name__, template_folder="templates")
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
    # Giảm log HTTP mỗi 250ms của Flask để không làm rối console
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    shutdown_ev = stop_event or threading.Event()

    @app.route("/")
    def index():
        resp = make_response(render_template("index.html"))
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.route("/video_feed")
    def video_feed():
        def generate() -> Generator[bytes, None, None]:
            interval = 1.0 / float(config.STREAM_FPS)
            while not shutdown_ev.is_set():
                frame = vision.get_jpeg_frame()
                if frame:
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                        + frame + b"\r\n"
                    )
                shutdown_ev.wait(interval)

        return Response(
            generate(),
            mimetype="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.route("/api/status")
    def api_status():
        _, recent = uart.get_events_since(0)
        return jsonify(build_snapshot(uart, vision, fsm, events=recent[-10:]))

    @app.route("/api/stream")
    def api_stream():
        def event_stream() -> Generator[str, None, None]:
            last_seq, _ = uart.get_events_since(0)
            while not shutdown_ev.is_set():
                last_seq, new_events = uart.get_events_since(last_seq)
                payload = json.dumps(
                    build_snapshot(uart, vision, fsm, events=new_events),
                    ensure_ascii=False,
                )
                yield f"data: {payload}\n\n"
                shutdown_ev.wait(config.WEB_PUSH_PERIOD_S)

        return Response(
            event_stream(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    def _num(data: dict, key: str, default, cast=int):
        """Đọc số từ JSON an toàn; giá trị sai kiểu -> ValueError (trả 400)."""
        try:
            return cast(data.get(key, default))
        except (TypeError, ValueError):
            raise ValueError(f"Tham số '{key}' không hợp lệ")

    @app.errorhandler(ValueError)
    def _bad_request(exc):
        return jsonify({"ok": False, "message": str(exc)}), 400

    @app.route("/api/dispatch", methods=["POST"])
    def api_dispatch():
        data = request.get_json(silent=True) or {}
        ok, msg = fsm.dispatch_station(_num(data, "station", 0))
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.route("/api/cancel", methods=["POST"])
    def api_cancel():
        ok, msg = fsm.cancel_mission()
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.route("/api/estop", methods=["POST"])
    def api_estop():
        data = request.get_json(silent=True) or {}
        active = bool(data.get("active", True))
        ok, msg = fsm.trigger_estop() if active else fsm.release_estop()
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.route("/api/clear_faults", methods=["POST"])
    def api_clear_faults():
        ok, msg = fsm.release_estop()
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.route("/api/confirm_dock", methods=["POST"])
    def api_confirm_dock():
        ok, msg = fsm.confirm_unloaded()
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.route("/api/manual", methods=["POST"])
    def api_manual():
        data = request.get_json(silent=True) or {}
        ok, msg = fsm.manual_drive(_num(data, "left", 0), _num(data, "right", 0),
                                   duration_s=_num(data, "duration", 0.45, float))
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.route("/api/mock/sonar", methods=["POST"])
    def api_mock_sonar():
        """Chỉ hoạt động ở chế độ --mock-uart: giả lập vật cản để test FSM trên laptop."""
        if not uart.mock:
            return jsonify({"ok": False, "message": "Chỉ dùng được ở chế độ --mock-uart"}), 400
        data = request.get_json(silent=True) or {}
        values = [_num(data, k, 1500) for k in ("left", "mid", "right")]
        uart.mock_set_sonar(*values)
        if "estop" in data:
            uart.mock_set_estop(bool(data["estop"]))
        return jsonify({"ok": True, "message": f"Mock siêu âm = {values} mm"})

    @app.route("/api/shutdown", methods=["POST"])
    def api_shutdown():
        fsm.trigger_estop()
        if not config.IS_LINUX:
            return jsonify({"ok": False,
                            "message": "Đang chạy trên Windows/Laptop: chỉ dừng xe, không tắt hệ điều hành."})
        log.warning("Nhận lệnh tắt máy an toàn từ Web Dashboard -> gọi sudo poweroff")
        try:
            subprocess.Popen(["sudo", "-n", "poweroff"])
        except OSError as exc:
            return jsonify({"ok": False, "message": f"Không gọi được poweroff: {exc}"}), 500
        return jsonify({"ok": True, "message": "Raspberry Pi 4 đang tắt máy an toàn (Safe-Shutdown)..."})

    return app
