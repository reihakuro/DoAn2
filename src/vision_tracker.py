"""
Thu nhận hình ảnh Webcam Logitech C270, nhận diện mốc trạm ArUco (DICT_4X4_50)
và bộ điều khiển PD lọc thông thấp bám mốc (Visual Servoing).

Chạy nền 1 luồng độc lập:
  * Mở camera với V4L2 + MJPEG (1280x720 @ 30 FPS trên Raspberry Pi 4) hoặc
    DirectShow trên Windows (khi test trên laptop).
  * Liên tục đọc khung hình mới nhất (loại bỏ trễ buffer), phát hiện toàn bộ
    mốc ArUco trong khung hình, tính sai số lệch tâm chuẩn hóa e_norm [-1..+1],
    bề rộng mốc W_px và ước lượng khoảng cách dựa trên góc nhìn ngang (HFOV).
  * Vẽ HUD trực quan và nén khung hình JPEG thu nhỏ cho luồng MJPEG của Flask.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import sys
import threading
import time
from typing import Dict, Optional, Tuple

import cv2
import numpy as np

import config

log = logging.getLogger("vision")


@dataclasses.dataclass
class MarkerDetection:
    """Thông tin một mốc ArUco phát hiện được trong khung hình."""
    marker_id: int
    cx: float
    cy: float
    width_px: float
    width_ratio: float          # width_px / frame_width (bất biến theo độ phân giải)
    e_norm: float               # (cx - W/2) / (W/2) thuộc [-1.0, +1.0]
    dist_est_mm: float          # Khoảng cách ước lượng từ kích thước mốc thực tế 180 mm
    corners: Tuple[Tuple[float, float], ...]
    timestamp: float            # time.monotonic()

    def to_dict(self) -> dict:
        return {
            "marker_id": self.marker_id,
            "cx": round(self.cx, 1),
            "cy": round(self.cy, 1),
            "width_px": round(self.width_px, 1),
            "width_ratio": round(self.width_ratio, 4),
            "e_norm": round(self.e_norm, 4),
            "dist_est_mm": round(self.dist_est_mm, 0),
        }


class PDController:
    """Bộ điều khiển PD rời rạc có lọc thông thấp khâu đạo hàm (Discrete Filtered PD).

    Công thức:
        e_dot_f(k) = alpha * (e(k) - e(k-1)) / dt + (1 - alpha) * e_dot_f(k-1)
        u(k)       = clamp(Kp * e(k) + Kd * e_dot_f(k), -u_limit, +u_limit)

    Quy ước dấu điều khiển vi sai:
        * e > 0: tâm mốc nằm bên PHẢI tâm ảnh -> xe cần rẽ PHẢI -> tăng bánh TRÁI, giảm bánh PHẢI:
              PWM_L = clamp(pwm_base + u * pwm_scale, pwm_min, pwm_max)
              PWM_R = clamp(pwm_base - u * pwm_scale, pwm_min, pwm_max)
        * e < 0: tâm mốc nằm bên TRÁI tâm ảnh -> xe cần rẽ TRÁI -> giảm bánh TRÁI, tăng bánh PHẢI.
    """

    def __init__(
        self,
        kp: float = config.PD_KP,
        kd: float = config.PD_KD,
        alpha: float = config.PD_ALPHA,
        u_limit: float = config.PD_U_LIMIT,
    ):
        self.kp = kp
        self.kd = kd
        self.alpha = alpha
        self.u_limit = u_limit

        self._prev_e: Optional[float] = None
        self._prev_t: Optional[float] = None
        self._d_filt: float = 0.0
        self.last_u: float = 0.0

    def reset(self):
        """Xóa lịch sử đạo hàm khi chuyển trạng thái FSM để tránh giật (derivative kick)."""
        self._prev_e = None
        self._prev_t = None
        self._d_filt = 0.0
        self.last_u = 0.0

    def update(self, e_norm: float, now: Optional[float] = None) -> float:
        """Cập nhật sai số e_norm [-1..+1] và trả về tín hiệu điều khiển u [-u_limit..+u_limit]."""
        if now is None:
            now = time.monotonic()

        if self._prev_e is None or self._prev_t is None:
            self._d_filt = 0.0
        else:
            dt = now - self._prev_t
            if 0.002 < dt < 0.5:
                raw_d = (e_norm - self._prev_e) / dt
                self._d_filt = self.alpha * raw_d + (1.0 - self.alpha) * self._d_filt
            else:
                self._d_filt = 0.0

        self._prev_e = e_norm
        self._prev_t = now

        u = self.kp * e_norm + self.kd * self._d_filt
        u = max(-self.u_limit, min(self.u_limit, u))
        self.last_u = u
        return u

    def compute_wheel_commands(
        self,
        e_norm: float,
        pwm_base: float = config.NAV_PWM_BASE,
        pwm_scale: float = config.NAV_PWM_SCALE,
        pwm_min: float = config.NAV_PWM_MIN,
        pwm_max: float = config.NAV_PWM_MAX,
        now: Optional[float] = None,
    ) -> Tuple[int, int, float]:
        """Tính (v_left, v_right, u) trên thang [-100..+100] gửi xuống STM32."""
        u = self.update(e_norm, now=now)
        left = max(pwm_min, min(pwm_max, pwm_base + u * pwm_scale))
        right = max(pwm_min, min(pwm_max, pwm_base - u * pwm_scale))
        return int(round(left)), int(round(right)), u


class VisionTracker:
    """Luồng thu nhận ảnh camera, phát hiện mốc ArUco và xuất MJPEG stream."""

    def __init__(self, camera_index: int = config.CAMERA_INDEX):
        self._cam_index = camera_index
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Khởi tạo bộ nhận diện ArUco tương thích OpenCV 4.x & 5.x
        self._aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
        self._has_new_api = hasattr(cv2.aruco, "ArucoDetector")
        if self._has_new_api:
            self._params = cv2.aruco.DetectorParameters()
            self._params.adaptiveThreshWinSizeMax = 35
            if hasattr(cv2.aruco, "CORNER_REFINE_SUBPIX"):
                self._params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
            self._detector = cv2.aruco.ArucoDetector(self._aruco_dict, self._params)
        else:
            self._params = cv2.aruco.DetectorParameters_create()
            self._params.adaptiveThreshWinSizeMax = 35
            self._detector = None

        # Trạng thái chia sẻ an toàn luồng
        self._camera_ok = False
        self._frame_size = (config.CAM_WIDTH, config.CAM_HEIGHT)
        self._fps = 0.0
        self._detections: Dict[int, MarkerDetection] = {}
        self._target_marker_id: Optional[int] = None
        self._hud_state_text: str = "IDLE"
        self._jpeg_bytes: bytes = self._make_placeholder_jpeg("DANG KHOI DONG CAMERA...")
        self._last_jpeg_time: float = 0.0

    # ------------------------------------------------------------------ API
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._capture_loop, name="vision_loop", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)

    def set_overlay_info(self, target_marker_id: Optional[int], state_text: str):
        """FSM gọi hàm này để cập nhật thông tin vẽ lên HUD video."""
        with self._lock:
            self._target_marker_id = target_marker_id
            self._hud_state_text = state_text

    def get_detection(
        self,
        marker_id: Optional[int] = None,
        max_age: float = config.VISION_STALE_S,
        min_timestamp: float = 0.0,
    ) -> Optional[MarkerDetection]:
        """Lấy kết quả phát hiện mốc mới nhất (của `marker_id` hoặc mốc lớn nhất nếu None).

        `min_timestamp` dùng để bỏ qua các khung hình chụp trước khi xe dừng hẳn (chống nhòe).
        """
        now = time.monotonic()
        with self._lock:
            if marker_id is not None:
                det = self._detections.get(marker_id)
                if det and (now - det.timestamp <= max_age) and (det.timestamp >= min_timestamp):
                    return dataclasses.replace(det)
                return None

            valid = [
                d for d in self._detections.values()
                if (now - d.timestamp <= max_age) and (d.timestamp >= min_timestamp)
            ]
            if not valid:
                return None
            best = max(valid, key=lambda d: d.width_px)
            return dataclasses.replace(best)

    def get_all_detections(self, max_age: float = config.VISION_STALE_S) -> Dict[int, MarkerDetection]:
        now = time.monotonic()
        with self._lock:
            return {
                k: dataclasses.replace(v)
                for k, v in self._detections.items()
                if now - v.timestamp <= max_age
            }

    def get_jpeg_frame(self) -> bytes:
        """Trả về khung hình JPEG mới nhất cho luồng `/video_feed` của Flask."""
        with self._lock:
            return self._jpeg_bytes

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            valid = {
                k: v for k, v in self._detections.items()
                if now - v.timestamp <= config.VISION_STALE_S
            }
            target_det = None
            if self._target_marker_id is not None:
                d = valid.get(self._target_marker_id)
                if d is not None:
                    target_det = d.to_dict()
            elif valid:
                # Ở chế độ IDLE (chưa chọn trạm): vẫn hiển thị mốc lớn nhất để dễ kiểm tra camera
                target_det = max(valid.values(), key=lambda m: m.width_px).to_dict()
            return {
                "camera_ok": self._camera_ok,
                "resolution": list(self._frame_size),
                "fps": round(self._fps, 1),
                "target_marker_id": self._target_marker_id,
                "target": target_det,
                "visible_ids": sorted(valid.keys()),
            }

    # ------------------------------------------------------------- nội bộ
    def _detect_markers(self, gray: np.ndarray):
        if self._has_new_api:
            return self._detector.detectMarkers(gray)
        return cv2.aruco.detectMarkers(gray, self._aruco_dict, parameters=self._params)

    def _open_camera(self) -> Optional[cv2.VideoCapture]:
        candidates = [self._cam_index] + [i for i in (0, 1, 2) if i != self._cam_index]
        for idx in candidates:
            if self._stop.is_set():
                return None
            if config.IS_LINUX:
                cap = cv2.VideoCapture(idx, cv2.CAP_V4L2)
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            elif sys.platform.startswith("win"):
                cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
            else:
                cap = cv2.VideoCapture(idx)

            cap.set(cv2.CAP_PROP_FRAME_WIDTH, config.CAM_WIDTH)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, config.CAM_HEIGHT)
            cap.set(cv2.CAP_PROP_FPS, config.CAM_FPS)

            if cap.isOpened():
                ok, frame = cap.read()
                if ok and frame is not None:
                    h, w = frame.shape[:2]
                    log.info("Đã mở camera index %d (%dx%d)", idx, w, h)
                    with self._lock:
                        self._camera_ok = True
                        self._frame_size = (w, h)
                    return cap
                cap.release()
        return None

    def _capture_loop(self):
        cap: Optional[cv2.VideoCapture] = None
        prev_t = time.monotonic()
        fps_smooth = 0.0

        try:
            while not self._stop.is_set():
                try:
                    if cap is None:
                        cap = self._open_camera()
                        if cap is None:
                            with self._lock:
                                self._camera_ok = False
                                self._jpeg_bytes = self._make_placeholder_jpeg("KHONG TIM THAY WEBCAM C270")
                            self._stop.wait(2.0)
                            continue

                    ok, frame = cap.read()
                    if not ok or frame is None:
                        log.warning("Mất tín hiệu khung hình từ webcam, đang mở lại...")
                        cap.release()
                        cap = None
                        with self._lock:
                            self._camera_ok = False
                        self._stop.wait(0.5)
                        continue

                    now = time.monotonic()
                    dt = now - prev_t
                    prev_t = now
                    if dt > 0:
                        fps_smooth = 0.9 * fps_smooth + 0.1 * (1.0 / dt) if fps_smooth > 0 else (1.0 / dt)

                    h, w = frame.shape[:2]
                    half_w = w / 2.0
                    # Tiêu cự tương đương theo pixel từ góc nhìn ngang HFOV
                    focal_px = half_w / math.tan(math.radians(config.CAMERA_HFOV_DEG / 2.0))

                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    # Nếu webcam mở ở 1440p/4K: thu ảnh xám về <= 1280px để giữ trọn góc rộng
                    # mà vẫn bắt ArUco cực nhạy (tránh lỗi adaptive threshold khi viền mốc quá dày)
                    det_scale = 1.0
                    if w > config.ARUCO_DETECT_MAX_WIDTH:
                        det_scale = config.ARUCO_DETECT_MAX_WIDTH / float(w)
                        det_gray = cv2.resize(
                            gray,
                            (config.ARUCO_DETECT_MAX_WIDTH, max(1, int(round(h * det_scale)))),
                            interpolation=cv2.INTER_AREA,
                        )
                    else:
                        det_gray = gray
                    corners_list, ids, _ = self._detect_markers(det_gray)

                    found: Dict[int, MarkerDetection] = {}
                    if ids is not None and len(ids) > 0:
                        ids_flat = np.array(ids).flatten()
                        inv_scale = 1.0 / det_scale
                        for i, raw_id in enumerate(ids_flat):
                            marker_id = int(raw_id)
                            pts = np.array(corners_list[i], dtype=np.float32).reshape(-1, 2) * inv_scale
                            cx = float(np.mean(pts[:, 0]))
                            cy = float(np.mean(pts[:, 1]))

                            top_w = float(np.linalg.norm(pts[0] - pts[1]))
                            bot_w = float(np.linalg.norm(pts[2] - pts[3]))
                            width_px = (top_w + bot_w) / 2.0
                            width_ratio = width_px / float(w)
                            e_norm = (cx - half_w) / half_w
                            e_norm = max(-1.0, min(1.0, e_norm))
                            dist_est_mm = (config.MARKER_SIZE_MM * focal_px / width_px) if width_px > 1.0 else 9999.0

                            found[marker_id] = MarkerDetection(
                                marker_id=marker_id,
                                cx=cx,
                                cy=cy,
                                width_px=width_px,
                                width_ratio=width_ratio,
                                e_norm=e_norm,
                                dist_est_mm=dist_est_mm,
                                corners=tuple((float(p[0]), float(p[1])) for p in pts),
                                timestamp=now,
                            )

                    with self._lock:
                        self._fps = fps_smooth
                        self._frame_size = (w, h)
                        for mid, det in found.items():
                            self._detections[mid] = det
                        target_id = self._target_marker_id
                        state_text = self._hud_state_text

                    # Chỉ nén JPEG ở tần số STREAM_FPS để tiết kiệm CPU trên Pi 4
                    if now - self._last_jpeg_time >= (1.0 / config.STREAM_FPS):
                        self._last_jpeg_time = now
                        jpeg = self._render_stream_jpeg(frame, found, target_id, state_text, fps_smooth)
                        if jpeg is not None:
                            with self._lock:
                                self._jpeg_bytes = jpeg
                except Exception as exc:  # noqa: BLE001
                    log.exception("Lỗi trong luồng xử lý camera: %s", exc)
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:  # noqa: BLE001
                            pass
                        cap = None
                    with self._lock:
                        self._camera_ok = False
                    self._stop.wait(1.0)
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass

    def _render_stream_jpeg(
        self,
        frame: np.ndarray,
        found: Dict[int, MarkerDetection],
        target_id: Optional[int],
        state_text: str,
        fps: float,
    ) -> Optional[bytes]:
        h, w = frame.shape[:2]
        scale = config.STREAM_WIDTH / float(w)
        out_w = config.STREAM_WIDTH
        out_h = max(1, int(round(h * scale)))
        vis = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_AREA)

        mid_x = out_w // 2
        mid_y = out_h // 2

        # Đường tâm chuẩn trực (Crosshair)
        cv2.line(vis, (mid_x, 0), (mid_x, out_h), (90, 90, 90), 1)
        cv2.line(vis, (0, mid_y), (out_w, mid_y), (90, 90, 90), 1)

        # Vẽ các mốc phát hiện được
        for mid, det in found.items():
            pts = np.array([[int(x * scale), int(y * scale)] for x, y in det.corners], dtype=np.int32)
            is_target = (target_id is None) or (mid == target_id)
            color = (0, 255, 0) if is_target else (0, 180, 255)
            cv2.polylines(vis, [pts], True, color, 2)

            cx_s = int(det.cx * scale)
            cy_s = int(det.cy * scale)
            cv2.circle(vis, (cx_s, cy_s), 5, (0, 0, 255), -1)
            if is_target:
                cv2.line(vis, (mid_x, mid_y), (cx_s, cy_s), (0, 255, 255), 2)

            label = f"ID:{mid} e:{det.e_norm:+.2f} d:~{int(det.dist_est_mm)}mm"
            cv2.putText(
                vis, label, (int(pts[0][0]), max(18, int(pts[0][1]) - 8)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 2,
            )

        # Thanh trạng thái phía trên
        cv2.rectangle(vis, (0, 0), (out_w, 28), (15, 23, 42), -1)
        target_str = f"Tram {target_id + 1} (ID {target_id})" if target_id is not None else "Tu do"
        header = f"FSM: {state_text} | Muc tieu: {target_str} | {fps:.1f} FPS"
        cv2.putText(vis, header, (8, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (226, 232, 240), 1)

        ok, buf = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), config.STREAM_JPEG_QUALITY])
        return buf.tobytes() if ok else None

    @staticmethod
    def _make_placeholder_jpeg(message: str) -> bytes:
        img = np.zeros((360, 640, 3), dtype=np.uint8)
        img[:] = (15, 23, 42)
        cv2.putText(img, "AMR HCMUTE - VISION SYSTEM", (140, 150),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.75, (56, 189, 248), 2)
        cv2.putText(img, message, (150, 200),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65, (248, 113, 113), 2)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        return buf.tobytes() if ok else b""


# =============================================================================
# Chạy trực tiếp để kiểm tra nhanh VisionTracker + PDController
# =============================================================================
if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")

    tracker = VisionTracker()
    pd = PDController()
    tracker.start()
    try:
        while True:
            time.sleep(0.2)
            det = tracker.get_detection()
            if det:
                vl, vr, u = pd.compute_wheel_commands(det.e_norm)
                print(f"ID={det.marker_id}  e={det.e_norm:+.3f}  W={det.width_px:.0f}px  "
                      f"d~{det.dist_est_mm:.0f}mm  -> u={u:+.3f}  PWM=({vl}, {vr})")
            else:
                print("Đang tìm mốc ArUco...", tracker.status())
    except KeyboardInterrupt:
        pass
    finally:
        tracker.stop()
