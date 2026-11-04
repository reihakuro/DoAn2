"""
================================================================================
MODULE GIAO TIẾP UART NHỊ PHÂN VỚI STM32 (CHUẨN ĐA NỀN TẢNG LAPTOP & PI)
Đề tài: Robot tự hành vận chuyển linh kiện nội bộ (Đồ án 2 - HCMUTE)
Tác giả: Chống Định Khang - Phạm Trung Kiên
Hỗ trợ: Chạy mượt mà trên cả Windows (COMx) và Linux/Raspberry Pi (/dev/ttyUSBx)
Có chế độ Mock Simulation khi chưa cắm phần cứng trên Laptop.
================================================================================
"""

import sys
import time
import struct
import glob
import serial

import serial.tools.list_ports

# Tự động cấu hình chuẩn UTF-8 để không bị lỗi font trên Windows (cp1252)
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')

class STM32Bridge:
    def __init__(self, port=None, baudrate=115200, timeout=0.05, enable_simulation=True):
        self.baudrate = baudrate
        self.timeout = timeout
        self.enable_simulation = enable_simulation
        self.is_simulated = False
        self.ser = None

        # 1. Xác định cổng UART tự động nếu người dùng không truyền vào
        if port is None:
            self.port = self.auto_detect_port()
        else:
            self.port = port

        # 2. Khởi tạo kết nối Serial
        self.connect()

    def auto_detect_port(self):
        """Tự động quét cổng COM trên Windows hoặc /dev/ttyUSB* trên Linux siêu nhanh."""
        available_ports = [p.device for p in serial.tools.list_ports.comports()]

        if sys.platform.startswith("win"):
            if available_ports:
                return available_ports[0]
            return "COM3"
        else:
            ports = glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")
            if ports:
                return ports[0]
            elif available_ports:
                return available_ports[0]
            return "/dev/ttyUSB0"

    def connect(self):
        """Thực hiện kết nối với STM32."""
        try:
            print(f"[UART] Đang kết nối tới STM32 qua cổng {self.port} (Baudrate: {self.baudrate})...")
            self.ser = serial.Serial(self.port, self.baudrate, timeout=self.timeout)
            time.sleep(1.0) # Chờ ổn định đường truyền DTR
            self.is_simulated = False
            print(f"[UART] KẾT NỐI PHẦN CỨNG THÀNH CÔNG trên {self.port}!")
        except (OSError, serial.SerialException) as e:
            if self.enable_simulation:
                self.is_simulated = True
                print(f"[UART CẢNH BÁO] Không tìm thấy phần cứng STM32 tại {self.port} ({e}).")
                print(f"[UART INFO] KÍCH HOẠT CHẾ ĐỘ GIẢ LẬP (MOCK SIMULATION) để test code trên Laptop!")
            else:
                raise e

    def send_velocity(self, v_left, v_right):
        """
        Gửi lệnh vận tốc bánh trái và bánh phải (-100 đến +100).
        Đóng gói gói tin nhị phân:
        [HEADER 0xAA 0x55] [LEN] [MSG_TYPE 0x01] [PAYLOAD: 2 bytes v_L, 2 bytes v_R] [CHECKSUM]
        """
        v_left = max(-100, min(100, int(v_left)))
        v_right = max(-100, min(100, int(v_right)))

        if self.is_simulated:
            # Chế độ giả lập khi chạy trên Laptop không cắm mạch
            return True

        msg_type = 0x01 # Lệnh điều khiển vận tốc
        payload = struct.pack(">hh", v_left, v_right) # 2 số nguyên có dấu 16-bit Big-Endian
        length = len(payload) + 1 # Bao gồm msg_type

        # Tính XOR Checksum
        checksum = length ^ msg_type
        for b in payload:
            checksum ^= b

        packet = bytearray([0xAA, 0x55, length, msg_type]) + payload + bytearray([checksum])
        try:
            self.ser.write(packet)
            return True
        except serial.SerialException as e:
            print(f"[UART LỖI] Lỗi gửi dữ liệu: {e}")
            return False

    def send_heartbeat(self):
        """Gửi gói tin nhịp tim (Heartbeat 0x02) để reset bộ đếm Watchdog 300ms của STM32 khi xe dừng."""
        if self.is_simulated:
            return True

        msg_type = 0x02
        length = 1
        checksum = length ^ msg_type
        packet = bytearray([0xAA, 0x55, length, msg_type, checksum])
        try:
            self.ser.write(packet)
            return True
        except serial.SerialException:
            return False

    def read_telemetry(self):
        """Đọc gói tin phản hồi dữ liệu từ STM32 (nếu có)."""
        if self.is_simulated:
            # Trả về dữ liệu mẫu giả lập khi test trên Laptop
            return {
                "v_bat": 11.8, # Volt
                "us_left": 45, # cm
                "us_mid": 50,  # cm
                "us_right": 45,# cm
                "enc_left": 120,
                "enc_right": 120
            }

        # Đọc từ phần cứng thực tế
        if self.ser and self.ser.in_waiting >= 6:
            # Đọc byte và giải mã theo máy trạng thái (sẽ mở rộng ở Giai đoạn 3)
            pass
        return None

    def close(self):
        if self.ser and not self.is_simulated:
            self.send_velocity(0, 0) # Dừng xe an toàn trước khi ngắt kết nối
            self.ser.close()
            print("[UART] Đã đóng cổng kết nối an toàn.")

# ==============================================================================
# ĐOẠN CODE TEST NHANH KHI CHẠY TRỰC TIẾP FILE NÀY
# ==============================================================================
if __name__ == "__main__":
    print("=== TEST MODULE GIAO TIẾP UART ĐA NỀN TẢNG ===")
    bridge = STM32Bridge()

    print("[TEST] Thử gửi lệnh chạy tới (v_L=50, v_R=50)...")
    bridge.send_velocity(50, 50)
    time.sleep(1)

    print("[TEST] Thử gửi lệnh dừng xe (v_L=0, v_R=0)...")
    bridge.send_velocity(0, 0)

    bridge.close()
    print("=== TEST HOÀN TẤT THÀNH CÔNG ===")
