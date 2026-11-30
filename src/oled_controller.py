"""
Điều khiển màn hình OLED 0.91" I2C (SSD1306 128x32) gắn trên Raspberry Pi 4.

Sơ đồ chân (khớp báo cáo chương 3):
  * VCC -> Pin 1 (3.3V)
  * GND -> Pin 9 (GND)
  * SDA -> Pin 3 (GPIO 2 - I2C1 SDA)
  * SCL -> Pin 5 (GPIO 3 - I2C1 SCL)

Hiển thị 3 dòng thông tin trực quan, cập nhật mỗi 1 giây:
  * Dòng 1: Địa chỉ IP WiFi của Raspberry Pi 4 (để mở Web Dashboard).
  * Dòng 2: Điện áp Pin 4S (V) & phần trăm dung lượng (%).
  * Dòng 3: Trạng thái FSM hiện tại & Trạm mục tiêu.

Thiết kế không phụ thuộc thư viện ngoài khó cài (`luma.oled` / `adafruit-circuitpython-ssd1306`):
  * Trên Linux (Raspberry Pi): giao tiếp trực tiếp qua `/dev/i2c-1` bằng `fcntl.ioctl`
    (có sẵn trong Python chuẩn) hoặc `smbus2` nếu có.
  * Trên Windows / Laptop hoặc khi chưa cắm màn hình: tự động chuyển sang chế độ
    ẩn (no-op) mà không văng lỗi làm sập hệ thống.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from typing import Optional

try:
    from PIL import Image, ImageDraw, ImageFont
    _HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    _HAS_PIL = False

import config
from robot_fsm import RobotFSM
from uart_bridge import STM32Bridge

log = logging.getLogger("oled")

# Bảng nội suy điện áp 1 cell Li-ion (mV) -> % dung lượng (dùng cho pin 4S)
_CELL_OCV_TABLE = [
    (4200, 100),
    (4100, 90),
    (4000, 80),
    (3900, 68),
    (3800, 55),
    (3700, 40),
    (3600, 25),
    (3500, 12),
    (3300, 5),
    (3000, 0),
]


def estimate_battery_percent(bat_mv: int, cells: int = config.BATTERY_CELLS) -> int:
    """Nội suy phần trăm pin 4S từ tổng điện áp mV."""
    if bat_mv <= 0 or cells <= 0:
        return 0
    cell_mv = bat_mv / float(cells)
    if cell_mv >= _CELL_OCV_TABLE[0][0]:
        return 100
    if cell_mv <= _CELL_OCV_TABLE[-1][0]:
        return 0
    for i in range(len(_CELL_OCV_TABLE) - 1):
        v_hi, p_hi = _CELL_OCV_TABLE[i]
        v_lo, p_lo = _CELL_OCV_TABLE[i + 1]
        if v_lo <= cell_mv <= v_hi:
            ratio = (cell_mv - v_lo) / float(v_hi - v_lo)
            return int(round(p_lo + ratio * (p_hi - p_lo)))
    return 0


_ip_cache_lock = threading.Lock()
_ip_cache_val = "127.0.0.1"
_ip_cache_ts = 0.0


def get_local_ip(ttl_s: float = 10.0) -> str:
    """Lấy địa chỉ IP LAN/WiFi hiện tại của Raspberry Pi 4 (có cache 10s tránh tạo socket liên tục)."""
    global _ip_cache_val, _ip_cache_ts
    now = time.monotonic()
    with _ip_cache_lock:
        if _ip_cache_ts > 0 and (now - _ip_cache_ts) < ttl_s:
            return _ip_cache_val
    ip = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.2)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "127.0.0.1"
    with _ip_cache_lock:
        _ip_cache_val = ip
        _ip_cache_ts = now
    return ip


class _RawI2CDevice:
    """Giao tiếp I2C thuần qua `/dev/i2c-X` trên Linux (không cần cài thêm gói apt/pip)."""

    _I2C_SLAVE = 0x0703

    def __init__(self, bus: int, addr: int):
        import fcntl
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self._fd, self._I2C_SLAVE, addr)

    def write_bytes(self, data: bytes):
        os.write(self._fd, data)

    def close(self):
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


class SSD1306_128x32:
    """Driver nhẹ cho màn hình OLED SSD1306 128x32 qua I2C."""

    WIDTH = 128
    HEIGHT = 32
    PAGES = HEIGHT // 8

    _INIT_CMDS = bytes([
        0xAE,        # Display OFF
        0xD5, 0x80,  # Set Display Clock Divide Ratio
        0xA8, 0x1F,  # Set Multiplex Ratio = 31 (cho màn 128x32)
        0xD3, 0x00,  # Set Display Offset = 0
        0x40,        # Set Display Start Line = 0
        0x8D, 0x14,  # Charge Pump ON (nội suy từ 3.3V)
        0x20, 0x00,  # Memory Addressing Mode = Horizontal
        0xA1,        # Segment Re-map (lật ngang chuẩn)
        0xC8,        # COM Output Scan Direction (lật dọc chuẩn)
        0xDA, 0x02,  # COM Pins Hardware Configuration cho 128x32
        0x81, 0x8F,  # Contrast Control
        0xD9, 0xF1,  # Pre-charge Period
        0xDB, 0x40,  # VCOMH Deselect Level
        0xA4,        # Entire Display ON (resume to RAM)
        0xA6,        # Normal Display (không đảo màu)
        0x2E,        # Deactivate Scroll
        0xAF,        # Display ON
    ])

    def __init__(self, bus: int = config.OLED_I2C_BUS, addr: int = config.OLED_I2C_ADDR):
        self._dev = _RawI2CDevice(bus, addr)
        self._cmd(self._INIT_CMDS)

    def _cmd(self, cmds: bytes):
        # Control byte 0x00 báo cho SSD1306 biết các byte tiếp theo là lệnh
        self._dev.write_bytes(b"\x00" + cmds)

    def display_image(self, image: Image.Image):
        """Chuyển ảnh 1-bit kích thước 128x32 thành 512 byte GDDRAM và đẩy qua I2C."""
        mono = image.convert("1")
        pixels = mono.load()
        buf = bytearray(self.WIDTH * self.PAGES)
        idx = 0
        for page in range(self.PAGES):
            y_base = page * 8
            for x in range(self.WIDTH):
                byte = 0
                for bit in range(8):
                    if pixels[x, y_base + bit]:
                        byte |= (1 << bit)
                buf[idx] = byte
                idx += 1

        # Đặt cửa sổ địa chỉ cột (0..127) và trang (0..3)
        self._cmd(bytes([0x21, 0x00, self.WIDTH - 1, 0x22, 0x00, self.PAGES - 1]))
        # Gửi dữ liệu theo từng gói 32 byte (control byte 0x40 = dữ liệu GDDRAM)
        for i in range(0, len(buf), 32):
            self._dev.write_bytes(b"\x40" + bytes(buf[i:i + 32]))

    def clear(self):
        img = Image.new("1", (self.WIDTH, self.HEIGHT), 0)
        self.display_image(img)

    def close(self):
        try:
            self.clear()
            self._cmd(b"\xAE")  # Display OFF
        except OSError:
            pass
        self._dev.close()


class OLEDController:
    """Luồng nền cập nhật màn hình OLED 0.91" mỗi 1 giây."""

    def __init__(self, uart: STM32Bridge, fsm: RobotFSM, enabled: bool = True):
        self.uart = uart
        self.fsm = fsm
        self.enabled = enabled

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._oled: Optional[SSD1306_128x32] = None
        self._font = ImageFont.load_default() if _HAS_PIL else None

    def start(self):
        if not self.enabled:
            log.info("Đã tắt module OLED theo cấu hình (--no-oled)")
            return
        if not _HAS_PIL:
            log.warning("Thiếu thư viện Pillow (python3-pil): bỏ qua hiển thị OLED I2C")
            return
        if not config.IS_LINUX:
            log.info("Đang chạy trên Windows: bỏ qua khởi tạo phần cứng I2C OLED")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="oled_loop", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
        if self._oled is not None:
            self._oled.close()
            self._oled = None

    def _loop(self):
        try:
            self._oled = SSD1306_128x32(config.OLED_I2C_BUS, config.OLED_I2C_ADDR)
            log.info("Đã khởi tạo màn hình OLED SSD1306 128x32 tại I2C-%d (0x%02X)",
                     config.OLED_I2C_BUS, config.OLED_I2C_ADDR)
        except Exception as exc:
            log.warning("Không mở được màn hình OLED I2C (xe vẫn hoạt động bình thường): %s", exc)
            self._oled = None
            return

        while not self._stop.is_set():
            try:
                img = self._render_frame()
                self._oled.display_image(img)
            except Exception as exc:
                log.warning("Lỗi cập nhật OLED I2C: %s", exc)
                break
            self._stop.wait(config.OLED_PERIOD_S)

    def _render_frame(self) -> Image.Image:
        img = Image.new("1", (128, 32), 0)
        draw = ImageDraw.Draw(img)

        ip_str = get_local_ip()
        tel = self.uart.get_telemetry()
        fsm_st = self.fsm.get_status_dict()

        if tel is not None and tel.bat_mv > 0:
            v_bat = tel.bat_mv / 1000.0
            pct = estimate_battery_percent(tel.bat_mv)
            bat_str = f"Pin:{v_bat:4.1f}V ({pct:3d}%)"
        else:
            bat_str = "Pin: --.-V (---%)"

        state_code = fsm_st["state"]
        station = fsm_st["target_station"]
        st_suffix = f" [T{station}]" if station else ""
        line3 = f"FSM:{state_code[:10]}{st_suffix}"

        draw.text((0, 0), f"IP:{ip_str}:{config.WEB_PORT}", font=self._font, fill=1)
        draw.text((0, 11), bat_str, font=self._font, fill=1)
        draw.text((0, 22), line3, font=self._font, fill=1)
        return img
