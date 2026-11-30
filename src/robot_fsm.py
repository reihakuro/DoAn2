"""
Máy trạng thái hữu hạn (FSM) điều phối hành vi tự hành của robot AMR.

Các trạng thái (giá trị chuỗi hiển thị trên Web / OLED):
  * IDLE             : Đứng yên (UART tự gửi heartbeat), chờ lệnh chọn trạm hoặc điều khiển tay.
  * SEARCH           : Xoay tại chỗ theo nhịp ngắn (xoay - dừng - chụp) tìm mốc mục tiêu.
                       Quá 8 s không thấy -> ERROR.
  * ALIGN            : Nhích xoay căn tâm mốc đến khi |e_norm| < 0.08.
  * NAVIGATE         : Bám mốc bằng PD lọc thông thấp. Siêu âm bất kỳ < 30 cm -> OBSTACLE.
                       W_px >= 220 px (720p) -> APPROACH_DOCKING.
  * APPROACH_DOCKING : Bò chậm (~35 %). Tin siêu âm giữa + kích thước mốc.
                       US giữa <= 12 cm và W_px >= 360 px -> DOCKING.
  * DOCKING          : Phanh, còi báo hoàn thành, chờ người xác nhận bốc/dỡ -> IDLE.
  * OBSTACLE         : Dừng, còi cảnh báo. Thoáng > 35 cm liên tục 1.5 s -> chạy tiếp.
                       Bị chặn quá 6 s -> báo động kẹt đường lên Web (vẫn tiếp tục chờ).
  * EMERGENCY_STOP   : Vận tốc = 0 (nút đỏ trên Web, E-Stop cơ khí, STM32 chuẩn bị ngắt nguồn).
  * ERROR            : Lỗi cần người can thiệp (không tìm thấy mốc, kẹt bánh, pin cạn,
                       mất telemetry, quá hành trình cập trạm).

Nguyên tắc an toàn: mọi nhánh lỗi / ngoại lệ đều trả về lệnh (0, 0); vòng lặp FSM có
try-except bao ngoài để một lỗi lập trình không bao giờ để xe chạy theo lệnh cũ.
"""

from __future__ import annotations

import enum
import logging
import threading
import time
from typing import Optional, Tuple

import config
from uart_bridge import STM32Bridge, Telemetry
from vision_tracker import MarkerDetection, PDController, VisionTracker

log = logging.getLogger("fsm")

STOP: Tuple[int, int] = (0, 0)


class RobotState(str, enum.Enum):
    IDLE = "IDLE"
    SEARCH = "SEARCH"
    ALIGN = "ALIGN"
    NAVIGATE = "NAVIGATE"
    APPROACH_DOCKING = "APPROACH_DOCKING"
    DOCKING = "DOCKING"
    OBSTACLE = "OBSTACLE"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    ERROR = "ERROR"


# Các trạng thái xe tự chạy (cần telemetry còn sống và được giám sát cờ bảo vệ)
_AUTONOMOUS_STATES = {
    RobotState.SEARCH, RobotState.ALIGN, RobotState.NAVIGATE,
    RobotState.APPROACH_DOCKING, RobotState.OBSTACLE,
}


def _travel_mm(start: Optional[Tuple[int, int]], tel: Optional[Telemetry]) -> float:
    """Quãng đường trung bình 2 bánh (mm) kể từ mốc encoder `start`."""
    if start is None or tel is None:
        return 0.0
    dl = abs(tel.enc_total[0] - start[0])
    dr = abs(tel.enc_total[1] - start[1])
    return 0.5 * (dl + dr) * config.MM_PER_PULSE


class RobotFSM:
    def __init__(self, uart: STM32Bridge, vision: VisionTracker):
        self.uart = uart
        self.vision = vision
        self.pd = PDController()

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._state: RobotState = RobotState.IDLE
        self._state_enter_t: float = time.monotonic()
        self._target_station: Optional[int] = None
        self._target_marker_id: Optional[int] = None
        self._error_reason: str = ""
        self._status_note: str = "Sẵn sàng nhận lệnh"
        self._alarm_text: str = ""

        # Step-and-Wait (SEARCH / ALIGN) chống nhòe ảnh
        self._phase_end_t: float = 0.0
        self._is_pulsing: bool = False
        self._stopped_since_t: float = 0.0
        self._align_ok_count: int = 0
        self._search_dir: int = 1       # +1: xoay phải, -1: xoay trái

        # Theo dõi mốc, vật cản và quãng đường cập trạm
        self._last_seen_t: float = 0.0
        self._last_width_ratio: float = 0.0
        self._resume_state: RobotState = RobotState.NAVIGATE
        self._obstacle_clear_since: Optional[float] = None
        self._jam_alarm_sent: bool = False
        self._approach_start_enc: Optional[Tuple[int, int]] = None
        self._blind_start_enc: Optional[Tuple[int, int]] = None

        # Điều khiển tay (Manual Jog) khi đang ở IDLE
        self._manual_cmd: Tuple[int, int] = STOP
        self._manual_expire_t: float = 0.0

    # ------------------------------------------------------------------ API
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="fsm_loop", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self.uart.set_velocity(0, 0)

    def dispatch_station(self, station_id: int) -> Tuple[bool, str]:
        """Giao nhiệm vụ chạy tới Trạm 1, 2 hoặc 3."""
        if station_id not in config.STATION_MARKERS:
            return False, f"Trạm {station_id} không hợp lệ (chỉ hỗ trợ 1, 2, 3)"
        with self._lock:
            if self._state == RobotState.EMERGENCY_STOP:
                return False, "Đang Dừng khẩn cấp (E-Stop), hãy mở khóa trước"
            if self._state == RobotState.ERROR:
                return False, f"Đang có lỗi: {self._error_reason}. Hãy bấm Mở khóa trước"
            tel = self.uart.get_telemetry()
            if not self._telemetry_alive(tel):
                return False, "Chưa nhận được telemetry từ STM32 - không thể chạy tự động"
            marker_id = config.STATION_MARKERS[station_id]
            self._target_station = station_id
            self._target_marker_id = marker_id
            self._error_reason = ""
            self._alarm_text = ""
            self._manual_cmd = STOP
            self._last_width_ratio = 0.0
            self.pd.reset()
            self._transition(RobotState.SEARCH,
                             f"Đang tìm mốc Trạm {station_id} (Marker ID {marker_id})")
        self.uart.buzzer(config.BUZZ_SHORT)
        return True, f"Đã nhận lệnh đi Trạm {station_id} (ID {marker_id})"

    def cancel_mission(self) -> Tuple[bool, str]:
        """Hủy hành trình hiện tại, đưa xe về IDLE."""
        with self._lock:
            if self._state == RobotState.EMERGENCY_STOP:
                return False, "Đang E-Stop, dùng nút Mở khóa để thoát"
            self._clear_mission()
            self._transition(RobotState.IDLE, "Đã hủy nhiệm vụ, xe đứng yên")
        self.uart.set_velocity(0, 0)
        return True, "Đã dừng nhiệm vụ và đưa xe về IDLE"

    def trigger_estop(self) -> Tuple[bool, str]:
        """Kích hoạt dừng khẩn cấp ngay lập tức."""
        with self._lock:
            self._manual_cmd = STOP
            self._manual_expire_t = 0.0
            self._transition(RobotState.EMERGENCY_STOP, "DỪNG KHẨN CẤP (E-STOP) từ giao diện điều hành")
        self.uart.set_velocity(0, 0)
        self.uart.buzzer(config.BUZZ_LONG)
        return True, "Đã kích hoạt Dừng khẩn cấp (E-Stop)"

    def release_estop(self) -> Tuple[bool, str]:
        """Giải phóng E-Stop hoặc xóa lỗi, đưa xe về IDLE."""
        tel = self.uart.get_telemetry()
        if self._telemetry_alive(tel) and tel.has(config.FLAG_HW_ESTOP):
            return False, "Nút E-Stop cơ khí trên xe vẫn đang nhấn - hãy nhả nút trước"
        with self._lock:
            self._clear_mission()
            self._transition(RobotState.IDLE, "Đã mở khóa E-Stop / xóa lỗi, sẵn sàng")
        self.uart.clear_faults()
        self.uart.set_velocity(0, 0)
        return True, "Đã giải phóng E-Stop và xóa cờ lỗi"

    def confirm_unloaded(self) -> Tuple[bool, str]:
        """Xác nhận đã bốc/dỡ linh kiện xong tại trạm -> IDLE."""
        with self._lock:
            if self._state != RobotState.DOCKING:
                return False, f"Xe chưa cập trạm (trạng thái hiện tại: {self._state.value})"
            station = self._target_station
            self._clear_mission()
            self._transition(RobotState.IDLE, f"Đã hoàn tất giao hàng tại Trạm {station}")
        self.uart.buzzer(config.BUZZ_SHORT)
        return True, "Đã xác nhận bốc/dỡ hàng xong, xe về IDLE"

    def manual_drive(self, v_left: int, v_right: int, duration_s: float = 0.4) -> Tuple[bool, str]:
        """Điều khiển tay (chỉ cho phép khi xe đang ở IDLE). Lệnh tự hết hạn sau duration_s."""
        with self._lock:
            if self._state != RobotState.IDLE:
                return False, "Chỉ điều khiển tay được khi xe đang ở IDLE"
            v_l = max(-100, min(100, int(v_left)))
            v_r = max(-100, min(100, int(v_right)))
            self._manual_cmd = (v_l, v_r)
            self._manual_expire_t = time.monotonic() + max(0.1, min(1.5, float(duration_s)))
            self._status_note = f"Điều khiển tay ({v_l}, {v_r})" if (v_l or v_r) else "Sẵn sàng nhận lệnh"
        return True, f"Manual ({v_l}, {v_r})"

    def get_status_dict(self) -> dict:
        now = time.monotonic()
        with self._lock:
            return {
                "state": self._state.value,
                "state_elapsed_s": round(now - self._state_enter_t, 1),
                "target_station": self._target_station,
                "target_marker_id": self._target_marker_id,
                "note": self._status_note,
                "error_reason": self._error_reason,
                "alarm": self._alarm_text,
                "pd_u": round(self.pd.last_u, 3),
            }

    # ------------------------------------------------------------- nội bộ
    def _telemetry_alive(self, tel: Optional[Telemetry]) -> bool:
        return tel is not None and (time.monotonic() - tel.timestamp) <= config.TELEMETRY_STALE_S

    def _clear_mission(self):
        self._target_station = None
        self._target_marker_id = None
        self._error_reason = ""
        self._alarm_text = ""
        self._manual_cmd = STOP
        self._manual_expire_t = 0.0
        self.pd.reset()

    def _transition(self, new_state: RobotState, note: str = ""):
        now = time.monotonic()
        old_state = self._state
        self._state = new_state
        self._state_enter_t = now
        if note:
            self._status_note = note

        self._is_pulsing = False
        self._phase_end_t = now
        self._stopped_since_t = now
        self._align_ok_count = 0
        self._obstacle_clear_since = None
        if new_state != RobotState.OBSTACLE:
            self._jam_alarm_sent = False
            if old_state == RobotState.OBSTACLE:
                self._alarm_text = ""
        if new_state in (RobotState.NAVIGATE, RobotState.APPROACH_DOCKING):
            self._last_seen_t = now
        if old_state != new_state:
            log.info("FSM: %s -> %s (%s)", old_state.value, new_state.value, note)

    def _enter_error(self, reason: str):
        self._error_reason = reason
        self._transition(RobotState.ERROR, f"LỖI: {reason}")
        self.uart.buzzer(config.BUZZ_LONG)

    def _enter_obstacle(self, resume: RobotState, note: str):
        self._resume_state = resume
        self._transition(RobotState.OBSTACLE, note)
        self.uart.buzzer(config.BUZZ_DOUBLE)

    def _run_loop(self):
        next_t = time.monotonic()
        while not self._stop.is_set():
            cmd = STOP
            try:
                now = time.monotonic()
                tel = self.uart.get_telemetry()
                with self._lock:
                    cmd = self._step(now, tel)
                    state_text = self._state.value
                    target_id = self._target_marker_id
                self.vision.set_overlay_info(target_id, state_text)
            except Exception:  # noqa: BLE001 - lỗi bất kỳ -> dừng xe, báo ERROR
                log.exception("Lỗi trong vòng lặp FSM - phanh xe")
                cmd = STOP
                with self._lock:
                    if self._state not in (RobotState.ERROR, RobotState.EMERGENCY_STOP):
                        self._enter_error("Lỗi phần mềm trong FSM (xem log)")
            finally:
                self.uart.set_velocity(cmd[0], cmd[1])

            next_t += config.FSM_PERIOD_S
            delay = next_t - time.monotonic()
            if delay < 0:
                next_t = time.monotonic()
                delay = 0
            self._stop.wait(delay)

    def _step(self, now: float, tel: Optional[Telemetry]) -> Tuple[int, int]:
        state = self._state
        alive = self._telemetry_alive(tel)

        # 1. Bảo vệ toàn cục theo cờ phần cứng STM32
        if alive:
            if tel.has(config.FLAG_HW_ESTOP) and state != RobotState.EMERGENCY_STOP:
                self._transition(RobotState.EMERGENCY_STOP, "Nút E-Stop cơ khí trên xe đã bị nhấn")
                return STOP
            if tel.has(config.FLAG_SHUTDOWN_PENDING) and state != RobotState.EMERGENCY_STOP:
                self._transition(RobotState.EMERGENCY_STOP, "STM32 đang chuẩn bị ngắt nguồn")
                return STOP

        if state in _AUTONOMOUS_STATES:
            if not alive:
                self._enter_error("Mất telemetry STM32 (không còn dữ liệu siêu âm) - đã phanh")
                return STOP
            stall_l = tel.has(config.FLAG_STALL_LEFT)
            stall_r = tel.has(config.FLAG_STALL_RIGHT)
            if stall_l or stall_r:
                side = "cả hai bánh" if (stall_l and stall_r) else ("bánh trái" if stall_l else "bánh phải")
                self._enter_error(f"Kẹt động cơ {side} (Stall Protection)")
                return STOP
            if tel.has(config.FLAG_BAT_CRITICAL):
                self._enter_error(f"Pin 4S cạn ({tel.bat_mv} mV)")
                return STOP
            sonar_fault = (config.FLAG_SONAR_FAULT_L | config.FLAG_SONAR_FAULT_M
                           | config.FLAG_SONAR_FAULT_R)
            if state in (RobotState.NAVIGATE, RobotState.APPROACH_DOCKING) and tel.flags & sonar_fault:
                self._enter_error(f"Cảm biến siêu âm lỗi (flags=0x{tel.flags:03X}) - không chạy mù")
                return STOP

        # 2. Xử lý từng trạng thái
        if state == RobotState.IDLE:
            if now < self._manual_expire_t:
                return self._manual_cmd
            self._manual_cmd = STOP
            return STOP
        if state in (RobotState.EMERGENCY_STOP, RobotState.ERROR):
            return STOP
        if state == RobotState.DOCKING:
            if config.DOCK_AUTO_RELEASE_S > 0 and now - self._state_enter_t >= config.DOCK_AUTO_RELEASE_S:
                self._clear_mission()
                self._transition(RobotState.IDLE, "Tự động hoàn tất cập trạm")
            return STOP
        if state == RobotState.SEARCH:
            return self._step_search(now)
        if state == RobotState.ALIGN:
            return self._step_align(now)
        if state == RobotState.NAVIGATE:
            return self._step_navigate(now, tel)
        if state == RobotState.APPROACH_DOCKING:
            return self._step_approach(now, tel)
        if state == RobotState.OBSTACLE:
            return self._step_obstacle(now, tel)
        return STOP

    # ------------------------------------------------ chi tiết từng trạng thái
    def _step_search(self, now: float) -> Tuple[int, int]:
        target_id = self._target_marker_id
        if now - self._state_enter_t > config.SEARCH_TIMEOUT_S:
            self._enter_error(f"Quay tìm quá {config.SEARCH_TIMEOUT_S:.0f}s không thấy mốc ID {target_id}")
            return STOP

        # Chỉ tin ảnh chụp khi xe đã dừng hẳn đủ CAMERA_SETTLE_S
        if not self._is_pulsing and now - self._stopped_since_t >= config.CAMERA_SETTLE_S:
            det = self.vision.get_detection(target_id, min_timestamp=self._stopped_since_t)
            if det is not None:
                self._search_dir = 1 if det.e_norm >= 0 else -1
                self.pd.reset()
                self._transition(RobotState.ALIGN,
                                 f"Đã thấy mốc ID {target_id} (e={det.e_norm:+.2f}), đang căn hướng")
                return STOP

        if now >= self._phase_end_t:
            if self._is_pulsing:
                self._is_pulsing = False
                self._stopped_since_t = now
                self._phase_end_t = now + config.SEARCH_PAUSE_S
            else:
                self._is_pulsing = True
                self._phase_end_t = now + config.SEARCH_PULSE_S

        if self._is_pulsing:
            cmd = config.SEARCH_ROTATE_CMD * self._search_dir
            return (cmd, -cmd)
        return STOP

    def _step_align(self, now: float) -> Tuple[int, int]:
        target_id = self._target_marker_id
        if now - self._state_enter_t > config.ALIGN_TIMEOUT_S:
            self.pd.reset()
            self._transition(RobotState.NAVIGATE, "Hết thời gian căn tĩnh, chuyển sang bám PD")
            return STOP

        if self._is_pulsing:
            if now >= self._phase_end_t:
                self._is_pulsing = False
                self._stopped_since_t = now
                self._phase_end_t = now + config.ALIGN_PAUSE_S
                return STOP
            cmd = config.ALIGN_ROTATE_CMD * self._search_dir
            return (cmd, -cmd)

        if now - self._stopped_since_t < config.CAMERA_SETTLE_S:
            return STOP

        det = self.vision.get_detection(target_id, min_timestamp=self._stopped_since_t)
        if det is None:
            if now - self._stopped_since_t > config.MARKER_LOST_TIMEOUT_S + config.CAMERA_SETTLE_S:
                self._transition(RobotState.SEARCH, f"Mất mốc ID {target_id} khi đang căn hướng")
            return STOP

        if abs(det.e_norm) < config.ALIGN_TOL:
            self._align_ok_count += 1
            if self._align_ok_count >= config.ALIGN_CONFIRM_FRAMES:
                self.pd.reset()
                self._transition(RobotState.NAVIGATE,
                                 f"Đã khóa tâm mốc ID {target_id} (e={det.e_norm:+.2f}), bắt đầu chạy")
            return STOP

        # Còn lệch -> 1 xung xoay có độ dài tỉ lệ |e|
        self._align_ok_count = 0
        if now >= self._phase_end_t:
            self._search_dir = 1 if det.e_norm > 0 else -1
            pulse = min(config.ALIGN_PULSE_MAX_S,
                        config.ALIGN_PULSE_MIN_S + config.ALIGN_PULSE_GAIN_S * abs(det.e_norm))
            self._is_pulsing = True
            self._phase_end_t = now + pulse
            cmd = config.ALIGN_ROTATE_CMD * self._search_dir
            return (cmd, -cmd)
        return STOP

    def _step_navigate(self, now: float, tel: Telemetry) -> Tuple[int, int]:
        target_id = self._target_marker_id

        if self._navigate_obstacle(tel):
            self._enter_obstacle(RobotState.NAVIGATE,
                                 f"Vật cản phía trước {list(tel.sonar_mm)} mm - tạm dừng")
            return STOP

        det = self.vision.get_detection(target_id)
        if det is None:
            if now - self._last_seen_t > config.MARKER_LOST_TIMEOUT_S:
                self._transition(RobotState.SEARCH, f"Mất mốc ID {target_id} quá {config.MARKER_LOST_TIMEOUT_S}s")
            return STOP

        self._last_seen_t = now
        self._last_width_ratio = det.width_ratio
        self._search_dir = 1 if det.e_norm >= 0 else -1

        if det.width_ratio >= config.APPROACH_WIDTH_RATIO:
            self._approach_start_enc = tel.enc_total
            self._blind_start_enc = None
            self._transition(RobotState.APPROACH_DOCKING,
                             f"Tiếp cận trạm (W={det.width_px:.0f}px, d~{det.dist_est_mm:.0f}mm), giảm tốc")
            return self._approach_cmd(det, now)

        vl, vr, u = self.pd.compute_wheel_commands(
            det.e_norm, config.NAV_PWM_BASE, config.NAV_PWM_SCALE,
            config.NAV_PWM_MIN, config.NAV_PWM_MAX, now=now)
        self._status_note = (f"Bám mốc ID {target_id}: e={det.e_norm:+.2f}, u={u:+.2f}, "
                             f"d~{det.dist_est_mm:.0f}mm, PWM=({vl},{vr})")
        return (vl, vr)

    def _step_approach(self, now: float, tel: Telemetry) -> Tuple[int, int]:
        target_id = self._target_marker_id
        us_l, us_m, us_r = tel.sonar_mm

        if now - self._state_enter_t > config.APPROACH_TIMEOUT_S:
            self._enter_error(f"Cập trạm quá {config.APPROACH_TIMEOUT_S:.0f}s chưa hoàn tất")
            return STOP
        traveled = _travel_mm(self._approach_start_enc, tel)
        if traveled > config.APPROACH_MAX_TRAVEL_MM:
            self._enter_error(f"Đi quá quãng cập trạm ({traveled:.0f} > {config.APPROACH_MAX_TRAVEL_MM} mm)")
            return STOP

        # 2 cảm biến chéo chỉ chống quẹt sườn ở cự ly rất gần
        if (0 < us_l <= config.APPROACH_SIDE_GUARD_MM) or (0 < us_r <= config.APPROACH_SIDE_GUARD_MM):
            self._enter_obstacle(RobotState.APPROACH_DOCKING,
                                 f"Vật cản sát sườn khi cập trạm ({list(tel.sonar_mm)} mm)")
            return STOP

        det = self.vision.get_detection(target_id)
        if det is not None:
            self._last_seen_t = now
            self._last_width_ratio = det.width_ratio
            self._blind_start_enc = None
        marker_big = self._last_width_ratio >= config.DOCK_WIDTH_RATIO

        if us_m > 0:
            # Điều kiện cập trạm chuẩn: US giữa <= 12 cm và mốc đủ lớn
            if us_m <= config.DOCK_STOP_MM:
                if marker_big:
                    return self._enter_docking(f"khoảng cách {us_m} mm")
                self._enter_obstacle(RobotState.APPROACH_DOCKING,
                                     f"Vật lạ chắn trước trạm (US={us_m} mm nhưng mốc còn nhỏ)")
                return STOP
            # Firmware STM32 đã tự chặn chiều tiến (ngưỡng 250 mm của firmware)
            if tel.has(config.FLAG_OBSTACLE) and us_m <= config.FIRMWARE_OBSTACLE_STOP_MM + 50:
                if marker_big:
                    return self._enter_docking(f"{us_m} mm - dừng bởi ngưỡng firmware")
                self._enter_obstacle(RobotState.APPROACH_DOCKING,
                                     f"Vật lạ chắn trước trạm (US={us_m} mm)")
                return STOP
            # Siêu âm ngắn hơn hẳn khoảng cách tới mốc -> có vật lạ ở giữa
            if det is not None and self._foreign_object(det, us_m):
                self._enter_obstacle(RobotState.APPROACH_DOCKING,
                                     f"Vật lạ giữa xe và mốc (US={us_m} mm, mốc~{det.dist_est_mm:.0f} mm)")
                return STOP

        # Chế độ giả lập: siêu âm cố định nên cập trạm theo kích thước mốc
        if self.uart.mock and det is not None and det.width_ratio >= config.DOCK_WIDTH_RATIO:
            return self._enter_docking(f"giả lập, W={det.width_px:.0f}px")

        if det is not None:
            return self._approach_cmd(det, now)

        # Mất mốc: nếu lần cuối mốc đã đủ lớn thì mốc đang tràn khung -> bò thẳng "mù"
        if marker_big and us_m > 0:
            if self._blind_start_enc is None:
                self._blind_start_enc = tel.enc_total
            blind = _travel_mm(self._blind_start_enc, tel)
            if blind > config.BLIND_APPROACH_MAX_MM:
                self._enter_error(f"Bò mù {blind:.0f} mm vẫn chưa tới điểm cập trạm (US={us_m} mm)")
                return STOP
            self.pd.reset()
            self._status_note = f"Mốc tràn khung, bò thẳng theo siêu âm: US={us_m} mm, đã đi {blind:.0f} mm"
            return (config.APPROACH_PWM_BASE, config.APPROACH_PWM_BASE)

        if now - self._last_seen_t > config.MARKER_LOST_TIMEOUT_S:
            self._transition(RobotState.SEARCH, f"Mất mốc ID {target_id} khi đang cập trạm")
        return STOP

    def _enter_docking(self, detail: str) -> Tuple[int, int]:
        self._transition(RobotState.DOCKING,
                         f"ĐÃ CẬP TRẠM {self._target_station} ({detail}). Chờ bốc/dỡ hàng")
        self.uart.buzzer(config.BUZZ_DOUBLE)
        return STOP

    def _approach_cmd(self, det: MarkerDetection, now: float) -> Tuple[int, int]:
        vl, vr, _ = self.pd.compute_wheel_commands(
            det.e_norm, config.APPROACH_PWM_BASE, config.APPROACH_PWM_SCALE,
            config.APPROACH_PWM_MIN, config.APPROACH_PWM_MAX, now=now)
        self._status_note = (f"Cập Trạm {self._target_station}: W={det.width_px:.0f}px, "
                             f"d~{det.dist_est_mm:.0f}mm, e={det.e_norm:+.2f}, PWM=({vl},{vr})")
        return (vl, vr)

    def _step_obstacle(self, now: float, tel: Telemetry) -> Tuple[int, int]:
        elapsed = now - self._state_enter_t
        if elapsed > config.OBSTACLE_JAM_S and not self._jam_alarm_sent:
            self._jam_alarm_sent = True
            self._alarm_text = f"KẸT ĐƯỜNG: vật cản chặn quá {config.OBSTACLE_JAM_S:.0f}s, cần dọn đường"
            self._status_note = self._alarm_text
            self.uart.buzzer(config.BUZZ_ALARM)
            log.warning(self._alarm_text)

        if self._obstacle_cleared(tel):
            if self._obstacle_clear_since is None:
                self._obstacle_clear_since = now
            elif now - self._obstacle_clear_since >= config.OBSTACLE_CLEAR_HOLD_S:
                self.pd.reset()
                self._alarm_text = ""
                self._transition(self._resume_state, "Đường đã thông thoáng, tiếp tục hành trình")
        else:
            self._obstacle_clear_since = None
        return STOP

    # ------------------------------------------------ tiện ích siêu âm
    @staticmethod
    def _navigate_obstacle(tel: Telemetry) -> bool:
        if tel.has(config.FLAG_OBSTACLE):
            return True
        return any(0 < d < config.OBSTACLE_STOP_MM for d in tel.sonar_mm)

    @staticmethod
    def _foreign_object(det: MarkerDetection, us_mid: int) -> bool:
        expected = det.dist_est_mm - config.CAM_TO_SONAR_OFFSET_MM
        return expected - us_mid > config.FOREIGN_OBJECT_MARGIN_MM

    def _obstacle_cleared(self, tel: Telemetry) -> bool:
        # Quy ước firmware: 0xFFFF = không có vật trong tầm 4 m (thoáng); 0 = chưa có số đo
        # hợp lệ -> KHÔNG coi là thoáng.
        if tel.has(config.FLAG_OBSTACLE) and self._resume_state == RobotState.NAVIGATE:
            return False
        us_l, us_m, us_r = tel.sonar_mm
        if self._resume_state == RobotState.APPROACH_DOCKING:
            # Gần trạm thì tường trạm luôn < 35 cm -> chỉ cần vật lạ đã rời đi
            sides_ok = all(d > config.APPROACH_SIDE_GUARD_MM + 50 for d in (us_l, us_r))
            det = self.vision.get_detection(self._target_marker_id)
            if det is not None and us_m > 0:
                return sides_ok and not self._foreign_object(det, us_m) and us_m > config.DOCK_STOP_MM
            return sides_ok and us_m > config.OBSTACLE_CLEAR_MM
        return all(d > config.OBSTACLE_CLEAR_MM for d in (us_l, us_m, us_r))
