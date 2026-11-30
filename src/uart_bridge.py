"""
Cầu nối UART giữa Raspberry Pi 4 và STM32F103C8T6 (qua mạch USB-TTL CP2102).

Chạy nền 2 luồng:
  * RX: đọc liên tục, giải mã cả telemetry ASCII (firmware hiện tại) lẫn khung nhị phân.
  * TX: gửi lệnh vận tốc 20 Hz. Nếu FSM ngừng cập nhật quá CMD_STALE_S thì tự gửi (0, 0)
        -> lớp an toàn thứ hai bên cạnh watchdog 300 ms của STM32.
Tự kết nối lại khi rút/cắm cáp. Có chế độ giả lập (mock) để test trên laptop.

------------------------------------------------------------------------------
GIAO THỨC KHUNG NHỊ PHÂN (Big-Endian)
    [0xAA] [0x55] [LEN] [MSG_TYPE] [PAYLOAD ...] [CHECKSUM]
    LEN      = 1 + số byte PAYLOAD (tính cả MSG_TYPE)
    CHECKSUM = LEN ^ MSG_TYPE ^ PAYLOAD[0] ^ ... ^ PAYLOAD[n-1]

  Pi -> STM32
    0x01 VELOCITY      payload: int16 v_left, int16 v_right   (thang -100..+100), LEN = 5
    0x02 HEARTBEAT     payload: rỗng, LEN = 1 - gửi mỗi 100 ms khi lệnh vận tốc = (0, 0)
    0x03 CLEAR_FAULTS  payload: rỗng, LEN = 1 (tương đương nhấn nhanh SW1 khi kẹt bánh)
    0x04 BUZZER        payload: uint8 pattern (1 ngắn, 2 kép, 3 dài, 4 báo động), LEN = 2

  STM32 -> Pi, 0x81 TELEMETRY - chấp nhận 2 dạng payload:
    a) Dạng chuẩn đề tài (13 byte, hoặc 14 byte nếu firmware đệm 1 byte dự phòng
       để LEN = 15):
        uint16 v_bat_mv, uint16 us_left_mm, uint16 us_mid_mm, uint16 us_right_mm,
        int16 enc_left_ticks, int16 enc_right_ticks, uint8 status_flags
        status_flags: bit0 E-Stop cơ khí, bit1 kẹt bánh (stall), bit2 pin yếu.
        enc_*_ticks được coi là bộ đếm tích lũy 16 bit (tràn vòng) -> Pi tự "mở vòng"
        để có tổng xung 32 bit và tự tính tốc độ xung/giây.
    b) Dạng mở rộng (22 byte):
        uint16 bat_mv, uint16 sonar_l/m/r_mm, int32 enc_total_l/r,
        int16 speed_l/r_pps, uint16 fault_flags (bit giống AMR_FLAG_*)

  Firmware "Giai đoạn 1" hiện chỉ phát dòng ASCII 5 Hz dạng:
    t=1234 VB=15800mV(0) US=1200/900/1500mm ENC=10/12 SPD=0/0 PWM=0/0 F=0x000 LOOP=85us
  Module này đọc được dòng đó, nên giám sát web chạy được ngay cả khi firmware
  chưa có bộ giải mã lệnh nhị phân.
------------------------------------------------------------------------------
"""

from __future__ import annotations

import collections
import dataclasses
import glob
import logging
import queue
import re
import struct
import sys
import threading
import time
from typing import Deque, Optional, Tuple

import serial
import serial.tools.list_ports

import config

log = logging.getLogger("uart")

HEADER_1 = 0xAA
HEADER_2 = 0x55
MAX_LEN = 64

MSG_VELOCITY = 0x01
MSG_HEARTBEAT = 0x02
MSG_CLEAR_FAULTS = 0x03
MSG_BUZZER = 0x04
MSG_TELEMETRY = 0x81

TELEMETRY_EXT_STRUCT = struct.Struct(">HHHHiihhH")   # 22 byte (dạng mở rộng)
TELEMETRY_STD_STRUCT = struct.Struct(">HHHHhhB")      # 13 byte (dạng chuẩn đề tài)

STATUS_BIT_ESTOP = 1 << 0
STATUS_BIT_STALL = 1 << 1
STATUS_BIT_LOW_BAT = 1 << 2

ASCII_TELEMETRY_RE = re.compile(
    r"t=(?P<t>\d+)\s+VB=(?P<vb>\d+)mV\((?P<bs>\d+)\)\s+"
    r"US=(?P<ul>\d+)/(?P<um>\d+)/(?P<ur>\d+)mm\s+"
    r"ENC=(?P<el>\d+)/(?P<er>\d+)\s+"
    r"SPD=(?P<sl>-?\d+)/(?P<sr>-?\d+)\s+"
    r"PWM=(?P<pl>-?\d+)/(?P<pr>-?\d+)\s+"
    r"F=0x(?P<f>[0-9A-Fa-f]+)"
)

# VID của các chip USB-UART phổ biến: CP210x, CH340, FTDI
_KNOWN_USB_UART_VIDS = {0x10C4, 0x1A86, 0x0403}


@dataclasses.dataclass
class Telemetry:
    timestamp: float                    # time.monotonic() lúc nhận
    bat_mv: int = 0
    sonar_mm: Tuple[int, int, int] = (0, 0, 0)     # trái, giữa, phải
    enc_total: Tuple[int, int] = (0, 0)
    speed_pps: Tuple[int, int] = (0, 0)
    pwm: Tuple[int, int] = (0, 0)
    flags: int = 0
    uptime_ms: int = 0
    source: str = "ascii"               # ascii | binary | mock

    def has(self, flag: int) -> bool:
        return bool(self.flags & flag)

    def to_dict(self) -> dict:
        return {
            "bat_mv": self.bat_mv,
            "sonar_mm": list(self.sonar_mm),
            "enc_total": list(self.enc_total),
            "speed_pps": list(self.speed_pps),
            "pwm": list(self.pwm),
            "flags": self.flags,
            "uptime_ms": self.uptime_ms,
            "source": self.source,
        }


def build_frame(msg_type: int, payload: bytes = b"") -> bytes:
    """Đóng gói một khung nhị phân theo giao thức."""
    length = len(payload) + 1
    if length > MAX_LEN:
        raise ValueError("payload quá dài")
    checksum = length ^ msg_type
    for b in payload:
        checksum ^= b
    return bytes([HEADER_1, HEADER_2, length, msg_type]) + payload + bytes([checksum])


def parse_ascii_telemetry(line: str, now: float) -> Optional[Telemetry]:
    m = ASCII_TELEMETRY_RE.search(line)
    if not m:
        return None
    g = m.groupdict()
    return Telemetry(
        timestamp=now,
        bat_mv=int(g["vb"]),
        sonar_mm=(int(g["ul"]), int(g["um"]), int(g["ur"])),
        enc_total=(int(g["el"]), int(g["er"])),
        speed_pps=(int(g["sl"]), int(g["sr"])),
        pwm=(int(g["pl"]), int(g["pr"])),
        flags=int(g["f"], 16),
        uptime_ms=int(g["t"]),
        source="ascii",
    )


class EncoderUnwrapper:
    """Mở vòng bộ đếm encoder 16 bit có dấu thành tổng xung 32 bit và tính tốc độ."""

    def __init__(self):
        self._last_raw: Optional[Tuple[int, int]] = None
        self._total = [0, 0]
        self._last_t: Optional[float] = None
        self._speed = (0, 0)

    def reset(self):
        self._last_raw = None
        self._last_t = None
        self._speed = (0, 0)

    def update(self, raw_l: int, raw_r: int, now: float) -> Tuple[Tuple[int, int], Tuple[int, int]]:
        if self._last_raw is None:
            self._last_raw = (raw_l, raw_r)
            self._last_t = now
            return (self._total[0], self._total[1]), (0, 0)

        deltas = []
        for i, raw in enumerate((raw_l, raw_r)):
            d = (raw - self._last_raw[i]) & 0xFFFF
            if d >= 0x8000:
                d -= 0x10000                     # tràn vòng theo chiều âm
            self._total[i] += d
            deltas.append(d)
        dt = now - (self._last_t or now)
        if dt > 0.02:
            self._speed = (int(round(deltas[0] / dt)), int(round(deltas[1] / dt)))
        self._last_raw = (raw_l, raw_r)
        self._last_t = now
        return (self._total[0], self._total[1]), self._speed


def parse_binary_telemetry(payload: bytes, now: float,
                           unwrapper: EncoderUnwrapper) -> Optional[Telemetry]:
    n = len(payload)
    if n == TELEMETRY_EXT_STRUCT.size:
        bat, ul, um, ur, el, er, sl, sr, flags = TELEMETRY_EXT_STRUCT.unpack(payload)
        return Telemetry(
            timestamp=now, bat_mv=bat, sonar_mm=(ul, um, ur), enc_total=(el, er),
            speed_pps=(sl, sr), flags=flags, source="binary",
        )
    if n in (TELEMETRY_STD_STRUCT.size, TELEMETRY_STD_STRUCT.size + 1):
        bat, ul, um, ur, el, er, status = TELEMETRY_STD_STRUCT.unpack(
            payload[:TELEMETRY_STD_STRUCT.size])
        flags = 0
        if status & STATUS_BIT_ESTOP:
            flags |= config.FLAG_HW_ESTOP
        if status & STATUS_BIT_STALL:
            flags |= config.FLAG_STALL_LEFT | config.FLAG_STALL_RIGHT
        if status & STATUS_BIT_LOW_BAT:
            flags |= config.FLAG_BAT_LOW
        enc_total, speed = unwrapper.update(el, er, now)
        return Telemetry(
            timestamp=now, bat_mv=bat, sonar_mm=(ul, um, ur), enc_total=enc_total,
            speed_pps=speed, flags=flags, source="binary",
        )
    log.debug("Gói telemetry độ dài lạ (%d byte), bỏ qua", n)
    return None


class StreamDecoder:
    """Bộ giải mã từng byte cho luồng trộn lẫn ASCII và khung nhị phân.

    Dòng ASCII không bao giờ chứa byte 0xAA, nên 0xAA luôn là dấu hiệu bắt đầu khung.
    """

    _WAIT, _HDR2, _LEN, _BODY = range(4)

    def __init__(self):
        self._state = self._WAIT
        self._ascii = bytearray()
        self._len = 0
        self._body = bytearray()

    def feed(self, data: bytes):
        """Trả về danh sách sự kiện: ("frame", type, payload) hoặc ("line", text)."""
        events = []
        for b in data:
            self._feed_byte(b, events)
        return events

    def _feed_byte(self, b: int, events: list):
        if self._state == self._WAIT:
            if b == HEADER_1:
                self._state = self._HDR2
            elif b == 0x0A:                      # '\n' kết thúc dòng ASCII
                text = self._ascii.decode("ascii", errors="replace").strip()
                self._ascii.clear()
                if text:
                    events.append(("line", text))
            elif b != 0x0D:
                if len(self._ascii) < 512:
                    self._ascii.append(b)
        elif self._state == self._HDR2:
            if b == HEADER_2:
                self._state = self._LEN
            else:
                self._state = self._WAIT
                self._feed_byte(b, events)       # byte này có thể là đầu khung mới
        elif self._state == self._LEN:
            if 1 <= b <= MAX_LEN:
                self._len = b
                self._body.clear()
                self._state = self._BODY
            else:
                self._state = self._WAIT
        else:  # _BODY: LEN byte (type + payload) + 1 byte checksum
            self._body.append(b)
            if len(self._body) == self._len + 1:
                checksum = self._len
                for x in self._body[:-1]:
                    checksum ^= x
                if checksum == self._body[-1]:
                    events.append(("frame", self._body[0], bytes(self._body[1:-1])))
                else:
                    log.debug("Sai checksum, bỏ khung")
                self._state = self._WAIT


def find_serial_port() -> Optional[str]:
    """Dò cổng USB-UART của CP2102. Trả về None nếu không thấy."""
    ports = list(serial.tools.list_ports.comports())
    for p in ports:
        if p.vid in _KNOWN_USB_UART_VIDS:
            return p.device
    if config.IS_LINUX:
        candidates = sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))
        if candidates:
            return candidates[0]
    return None


class STM32Bridge:
    def __init__(self, port: Optional[str] = None, baudrate: int = config.SERIAL_BAUD,
                 mock: bool = False):
        self._port_cfg = port
        self._baudrate = baudrate
        self.mock = mock

        self._ser: Optional[serial.Serial] = None
        self._port: Optional[str] = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._tx_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=32)

        self._cmd = (0, 0)
        self._cmd_time = 0.0
        self._telemetry: Optional[Telemetry] = None
        self._events: Deque[Tuple[int, str]] = collections.deque(maxlen=40)
        self._event_seq = 0
        self._rx_frames = 0
        self._tx_frames = 0
        self._unwrapper = EncoderUnwrapper()

        # Giả lập vật cản trong chế độ mock (để test FSM OBSTACLE trên laptop)
        self._mock_sonar = [1500, 1500, 1500]
        self._mock_estop = False

        self._threads = []

    # ------------------------------------------------------------------ API
    def start(self):
        if self.mock:
            log.warning("UART chạy chế độ GIẢ LẬP (mock) - không điều khiển phần cứng thật")
            targets = [self._mock_loop]
        else:
            targets = [self._rx_loop, self._tx_loop]
        for fn in targets:
            t = threading.Thread(target=fn, name=fn.__name__, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        """Dừng các luồng nền, gửi 3 khung phanh (0, 0) sạch không đè byte rồi đóng cổng."""
        self.set_velocity(0, 0)
        self._stop.set()
        for t in self._threads:
            t.join(timeout=1.5)
        self._threads.clear()
        if not self.mock:
            stop_frame = build_frame(MSG_VELOCITY, struct.pack(">hh", 0, 0))
            for _ in range(3):
                self._write(stop_frame)
                time.sleep(0.02)
        self._close()

    def set_velocity(self, left: float, right: float):
        """Đặt lệnh vận tốc (thang -100..+100). Phải gọi lại thường xuyên (< CMD_STALE_S)."""
        left = int(max(-100, min(100, round(left))))
        right = int(max(-100, min(100, round(right))))
        with self._lock:
            self._cmd = (left, right)
            self._cmd_time = time.monotonic()

    def clear_faults(self):
        self._enqueue(build_frame(MSG_CLEAR_FAULTS))

    def buzzer(self, pattern: int):
        self._enqueue(build_frame(MSG_BUZZER, bytes([pattern & 0xFF])))

    def mock_set_sonar(self, left: int, mid: int, right: int):
        """Chỉ dùng ở chế độ mock: đặt khoảng cách siêu âm giả lập (mm)."""
        with self._lock:
            self._mock_sonar = [int(left), int(mid), int(right)]

    def mock_set_estop(self, active: bool):
        """Chỉ dùng ở chế độ mock: giả lập nút E-Stop cơ khí."""
        with self._lock:
            self._mock_estop = bool(active)

    def get_telemetry(self) -> Optional[Telemetry]:
        with self._lock:
            return dataclasses.replace(self._telemetry) if self._telemetry else None

    def pop_events(self):
        """Lấy và xóa các dòng thông báo văn bản từ firmware."""
        with self._lock:
            items = [msg for _, msg in self._events]
            self._events.clear()
        return items

    def get_events_since(self, last_seq: int) -> Tuple[int, list]:
        """Lấy các dòng thông báo mới hơn `last_seq` (nhiều tab trình duyệt không cướp sự kiện nhau)."""
        with self._lock:
            items = [msg for seq, msg in self._events if seq > last_seq]
            return self._event_seq, items

    def status(self) -> dict:
        with self._lock:
            return {
                "connected": self.mock or self._ser is not None,
                "mock": self.mock,
                "port": "MOCK" if self.mock else self._port,
                "rx_frames": self._rx_frames,
                "tx_frames": self._tx_frames,
                "cmd": list(self._cmd),
            }

    # ------------------------------------------------------------- nội bộ
    def _enqueue(self, frame: bytes):
        if self.mock:
            return
        try:
            self._tx_queue.put_nowait(frame)
        except queue.Full:
            log.warning("Hàng đợi TX đầy, bỏ lệnh")

    def _current_cmd(self) -> Tuple[int, int]:
        with self._lock:
            if time.monotonic() - self._cmd_time > config.CMD_STALE_S:
                return (0, 0)
            return self._cmd

    def _open(self) -> bool:
        port = self._port_cfg or find_serial_port()
        if port is None:
            return False
        try:
            ser = serial.Serial(port, self._baudrate, timeout=0.05, write_timeout=0.1)
            ser.reset_input_buffer()
        except (serial.SerialException, OSError) as exc:
            log.warning("Không mở được %s: %s", port, exc)
            return False
        with self._lock:
            self._ser = ser
            self._port = port
        self._unwrapper.reset()
        log.info("Đã kết nối STM32 qua %s @ %d baud", port, self._baudrate)
        return True

    def _close(self):
        with self._lock:
            ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except (serial.SerialException, OSError):
                pass

    def _write(self, frame: bytes) -> bool:
        with self._write_lock:
            with self._lock:
                ser = self._ser
            if ser is None:
                return False
            try:
                ser.write(frame)
                with self._lock:
                    self._tx_frames += 1
                return True
            except (serial.SerialException, OSError, TypeError, ValueError, AttributeError) as exc:
                log.error("Lỗi ghi UART: %s", exc)
                self._close()
                return False

    def _rx_loop(self):
        decoder = StreamDecoder()
        last_missing_log = 0.0
        while not self._stop.is_set():
            try:
                with self._lock:
                    ser = self._ser
                if ser is None:
                    if not self._open():
                        now = time.monotonic()
                        if now - last_missing_log > 10.0:
                            log.warning("Chưa tìm thấy cổng UART của STM32, đang thử lại...")
                            last_missing_log = now
                        self._stop.wait(config.SERIAL_RECONNECT_S)
                    continue
                try:
                    data = ser.read(ser.in_waiting or 1)
                except (serial.SerialException, OSError, TypeError, ValueError, AttributeError) as exc:
                    log.error("Mất kết nối UART: %s", exc)
                    self._close()
                    continue
                if data:
                    self._handle_events(decoder.feed(data))
            except Exception as exc:  # noqa: BLE001
                log.exception("Lỗi ngoại lệ trong luồng RX UART: %s", exc)
                self._close()
                self._stop.wait(0.5)

    def _handle_events(self, events):
        now = time.monotonic()
        for ev in events:
            if ev[0] == "line":
                tel = parse_ascii_telemetry(ev[1], now)
                with self._lock:
                    if tel is not None:
                        self._telemetry = tel
                        self._rx_frames += 1
                    else:
                        self._event_seq += 1
                        self._events.append((self._event_seq, ev[1]))
                if tel is None:
                    log.info("STM32: %s", ev[1])
            elif ev[1] == MSG_TELEMETRY:
                tel = parse_binary_telemetry(ev[2], now, self._unwrapper)
                if tel is not None:
                    with self._lock:
                        self._telemetry = tel
                        self._rx_frames += 1

    def _tx_loop(self):
        next_t = time.monotonic()
        last_hb = 0.0
        while not self._stop.is_set():
            try:
                while True:
                    try:
                        self._write(self._tx_queue.get_nowait())
                    except queue.Empty:
                        break
                left, right = self._current_cmd()
                self._write(build_frame(MSG_VELOCITY, struct.pack(">hh", left, right)))
                now = time.monotonic()
                # Xe đứng yên: gửi thêm nhịp tim 0x02 mỗi 100 ms để reset watchdog 300 ms
                if left == 0 and right == 0 and now - last_hb >= config.HEARTBEAT_PERIOD_S:
                    self._write(build_frame(MSG_HEARTBEAT))
                    last_hb = now
            except Exception as exc:  # noqa: BLE001
                log.exception("Lỗi ngoại lệ trong luồng TX UART: %s", exc)
            next_t += config.UART_TX_PERIOD_S
            delay = next_t - time.monotonic()
            if delay < 0:
                next_t = time.monotonic()
                delay = 0
            self._stop.wait(delay)

    def _mock_loop(self):
        """Sinh telemetry giả: pin 15.6 V, siêu âm theo mock_set_sonar, encoder tăng theo lệnh."""
        enc = [0.0, 0.0]
        t0 = time.monotonic()
        while not self._stop.is_set():
            left, right = self._current_cmd()
            enc[0] += left * 0.05      # ~5 xung/s ở lệnh 100 (có dấu theo chiều quay)
            enc[1] += right * 0.05
            with self._lock:
                sonar = tuple(self._mock_sonar)
                flags = config.FLAG_HW_ESTOP if self._mock_estop else 0
            tel = Telemetry(
                timestamp=time.monotonic(), bat_mv=15600, sonar_mm=sonar,
                enc_total=(int(enc[0]), int(enc[1])), speed_pps=(left // 2, right // 2),
                pwm=(left * 55 // 10, right * 55 // 10), flags=flags,
                uptime_ms=int((time.monotonic() - t0) * 1000), source="mock",
            )
            with self._lock:
                self._telemetry = tel
                self._rx_frames += 1
                self._tx_frames += 1
            self._stop.wait(0.1)


# =============================================================================
# Chạy trực tiếp: theo dõi telemetry từ STM32 (Ctrl+C để thoát)
#   python src/uart_bridge.py            -> cổng tự dò
#   python src/uart_bridge.py COM5       -> chỉ định cổng
# =============================================================================
if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    bridge = STM32Bridge(port=sys.argv[1] if len(sys.argv) > 1 else None)
    bridge.start()
    try:
        while True:
            time.sleep(1.0)
            tel = bridge.get_telemetry()
            if tel:
                age = time.monotonic() - tel.timestamp
                print(f"[{tel.source}] pin={tel.bat_mv} mV  siêu âm={tel.sonar_mm} mm  "
                      f"enc={tel.enc_total}  flags=0x{tel.flags:03X}  (cũ {age:.1f} s)")
            else:
                print("Chưa có telemetry...", bridge.status())
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
