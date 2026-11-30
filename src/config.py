"""
Cấu hình tập trung cho phần mềm Raspberry Pi 4 của robot AMR vận chuyển linh kiện.

Mọi ngưỡng/tham số cần hiệu chỉnh thực nghiệm đều nằm ở đây để không phải sửa
logic trong các module khác. Các giá trị khớp với firmware STM32 trong thư mục
`stm32/` (amr_config.h, amr_app.c).
"""

import math
import sys

IS_LINUX = sys.platform.startswith("linux")

# =============================================================================
# 1. UART <-> STM32 (CP2102, 115200 8N1 - khớp huart1 trong stm32/Src/usart.c)
# =============================================================================
SERIAL_PORT = None              # None = tự dò (ưu tiên chip CP210x / CH340 / FTDI)
SERIAL_BAUD = 115200
SERIAL_RECONNECT_S = 2.0        # Chu kỳ thử kết nối lại khi rút cáp
UART_TX_PERIOD_S = 0.05         # Gửi lệnh vận tốc 20 Hz (phải < watchdog 300 ms của STM32)
HEARTBEAT_PERIOD_S = 0.10       # Gói nhịp tim 0x02 mỗi 100 ms khi xe đứng yên
CMD_STALE_S = 0.25              # FSM không cập nhật lệnh quá thời gian này -> tự gửi (0, 0)
TELEMETRY_STALE_S = 1.0         # Quá 1 s không có telemetry coi như mất liên lạc

# Cờ lỗi nội bộ (fault_flags) - 10 bit thấp khớp AMR_FLAG_* trong stm32/Inc/amr_config.h
FLAG_OBSTACLE = 1 << 0
FLAG_STALL_LEFT = 1 << 1
FLAG_STALL_RIGHT = 1 << 2
FLAG_BAT_LOW = 1 << 3
FLAG_BAT_CRITICAL = 1 << 4
FLAG_BAT_ABSENT = 1 << 5
FLAG_SONAR_FAULT_L = 1 << 6
FLAG_SONAR_FAULT_M = 1 << 7
FLAG_SONAR_FAULT_R = 1 << 8
FLAG_SHUTDOWN_PENDING = 1 << 9
FLAG_HW_ESTOP = 1 << 10         # Nút E-Stop cơ khí (bit 0 của status_flags trong gói 0x81)

# Hình học bánh xe (khớp ENCODER_PPR / WHEEL_DIAMETER_MM của firmware)
ENCODER_PPR = 20
WHEEL_DIAMETER_MM = 65.0
MM_PER_PULSE = math.pi * WHEEL_DIAMETER_MM / ENCODER_PPR   # ~10.2 mm/xung

# Pin 4S: ngưỡng cắt của firmware là 12.0 V, cảnh báo 13.6 V
BATTERY_CELLS = 4

# =============================================================================
# 2. CAMERA & ARUCO
# =============================================================================
CAMERA_INDEX = 0
if IS_LINUX:
    CAM_WIDTH, CAM_HEIGHT = 1280, 720      # Logitech C270 trên Raspberry Pi 4 (720p 16:9)
else:
    CAM_WIDTH, CAM_HEIGHT = 2560, 1440     # Webcam laptop 1440p trên Windows (mở trọn cảm biến góc rộng, không bị crop)
CAM_FPS = 30
ARUCO_DETECT_MAX_WIDTH = 1280   # Thu ảnh xám về ngang <= 1280 px trước khi quét ArUco (giữ trọn góc rộng 1440p, chống moiré & tăng FPS 4x)
CAMERA_HFOV_DEG = 60.0          # Góc nhìn ngang C270 (~60°) - dùng ước lượng khoảng cách
VISION_STALE_S = 0.35           # Kết quả nhận diện cũ hơn mức này thì bỏ qua

MARKER_SIZE_MM = 180.0          # Mốc in 18 cm x 18 cm, từ điển DICT_4X4_50
STATION_MARKERS = {1: 0, 2: 1, 3: 2}   # Trạm -> Marker ID

# Luồng video cho web (thu nhỏ để giảm tải CPU khi nén JPEG)
STREAM_WIDTH = 640
STREAM_FPS = 12
STREAM_JPEG_QUALITY = 70

# =============================================================================
# 3. BỘ ĐIỀU KHIỂN PD BÁM MỐC
#    Lệnh bánh xe dùng thang [-100, +100] của firmware (100 = PWM_DUTY_MAX_LIMIT).
# =============================================================================
PD_KP = 0.45
PD_KD = 0.08
PD_ALPHA = 0.25                 # Hệ số lọc thông thấp cho đạo hàm
PD_U_LIMIT = 0.5

NAV_PWM_BASE = 55
NAV_PWM_SCALE = 40
NAV_PWM_MIN = 35
NAV_PWM_MAX = 75

# =============================================================================
# 4. MÁY TRẠNG THÁI (FSM)
#    Ngưỡng điểm ảnh định nghĩa ở 720p (rộng 1280 px) rồi đổi sang TỈ LỆ khung hình
#    để chạy đúng cả trên webcam laptop độ phân giải khác.
# =============================================================================
REF_FRAME_WIDTH = 1280.0
FSM_PERIOD_S = 0.05             # 20 Hz

# SEARCH: xoay tại chỗ từng nhịp ngắn rồi dừng chụp ảnh (chống nhòe)
SEARCH_ROTATE_CMD = 45
SEARCH_PULSE_S = 0.15
SEARCH_PAUSE_S = 0.30
SEARCH_TIMEOUT_S = 8.0
CAMERA_SETTLE_S = 0.10          # Bỏ qua ảnh chụp khi xe vừa dừng (còn rung/nhòe)

# ALIGN: nhích xoay theo nhịp tỉ lệ với sai số đến khi |e| < ALIGN_TOL
ALIGN_TOL = 0.08
ALIGN_CONFIRM_FRAMES = 3
ALIGN_ROTATE_CMD = 40
ALIGN_PULSE_MIN_S = 0.04
ALIGN_PULSE_GAIN_S = 0.25       # thời gian nhịp = MIN + GAIN * |e|
ALIGN_PULSE_MAX_S = 0.20
ALIGN_PAUSE_S = 0.25
ALIGN_TIMEOUT_S = 6.0           # Quá thời gian -> chuyển NAVIGATE, để PD tự sửa

MARKER_LOST_TIMEOUT_S = 0.4     # Mất mốc lâu hơn mức này khi đang chạy -> SEARCH

# NAVIGATE / OBSTACLE: bất kỳ siêu âm nào < 30 cm -> dừng
OBSTACLE_STOP_MM = 300
OBSTACLE_CLEAR_MM = 350
OBSTACLE_CLEAR_HOLD_S = 1.5
OBSTACLE_JAM_S = 6.0            # Chặn quá lâu -> báo động kẹt đường lên Web (vẫn chờ)

# APPROACH_DOCKING
APPROACH_WIDTH_PX = 220         # W_px >= 220 px (720p) -> bắt đầu tiếp cận chậm
APPROACH_WIDTH_RATIO = APPROACH_WIDTH_PX / REF_FRAME_WIDTH
APPROACH_PWM_BASE = 35
APPROACH_PWM_SCALE = 15
APPROACH_PWM_MIN = 28
APPROACH_PWM_MAX = 45
APPROACH_SIDE_GUARD_MM = 100    # Khi cập trạm chỉ tin siêu âm giữa; 2 bên chỉ chống quẹt sát
APPROACH_MAX_TRAVEL_MM = 1500   # Đi quá quãng này mà chưa cập trạm -> lỗi (overshoot)
APPROACH_TIMEOUT_S = 25.0

# DOCKING: siêu âm giữa <= 12 cm VÀ W_px >= 360 px (720p)
DOCK_STOP_MM = 120
DOCK_WIDTH_PX = 360
DOCK_WIDTH_RATIO = DOCK_WIDTH_PX / REF_FRAME_WIDTH
# Ở cự ly ~15 cm, mốc 18 cm gần như tràn khung C270 (HFOV 60°) nên ArUco sẽ mất mốc.
# Nếu lần cuối thấy mốc đã đủ lớn, cho phép bò thẳng "mù" thêm tối đa quãng này,
# chỉ dựa vào siêu âm giữa + encoder.
BLIND_APPROACH_MAX_MM = 350
CAM_TO_SONAR_OFFSET_MM = 50     # Camera đặt lùi sau mặt siêu âm bao nhiêu mm
FOREIGN_OBJECT_MARGIN_MM = 250  # Siêu âm ngắn hơn khoảng cách mốc quá mức này -> vật lạ
DOCK_AUTO_RELEASE_S = 0         # 0 = chờ người bấm "Đã lấy hàng" trên web

# Firmware STM32 tự chặn chiều tiến khi siêu âm giữa <= 250 mm (OBSTACLE_STOP_MM_DEFAULT).
# Nếu DOCK_STOP_MM nhỏ hơn giá trị này, xe sẽ bị firmware giữ lại trước điểm cập trạm.
# FSM xử lý: firmware báo FLAG_OBSTACLE + mốc đủ lớn -> coi như đã cập trạm.
FIRMWARE_OBSTACLE_STOP_MM = 250

# Mã còi gửi sang STM32 (lệnh 0x04) - khớp thứ tự BuzzerPattern_t trong amr_buzzer.h
BUZZ_SHORT = 1
BUZZ_DOUBLE = 2
BUZZ_LONG = 3
BUZZ_ALARM = 4

# =============================================================================
# 5. WEB & OLED
# =============================================================================
WEB_HOST = "0.0.0.0"
WEB_PORT = 5000
WEB_PUSH_PERIOD_S = 0.25

OLED_I2C_BUS = 1
OLED_I2C_ADDR = 0x3C
OLED_PERIOD_S = 1.0
