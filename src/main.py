"""
Điểm khởi chạy chính (Entrypoint) của hệ thống phần mềm Raspberry Pi 4 (Master)
cho Robot Tự Hành Vận Chuyển Linh Kiện Nội Bộ (Đồ án 2 - HCMUTE).

Khởi tạo và điều phối đồng thời 5 thành phần:
  1. STM32Bridge    : Giao tiếp UART nhị phân & ASCII với STM32F103C8T6 (115200 baud).
  2. VisionTracker  : Thu nhận ảnh Webcam Logitech C270 & định vị mốc ArUco.
  3. RobotFSM       : Máy trạng thái hữu hạn & bộ điều khiển vi sai PD lọc thông thấp.
  4. OLEDController : Cập nhật màn hình I2C SSD1306 0.91" (IP, Pin 4S, FSM State).
  5. Flask Web App  : Giao diện điều hành & luồng video MJPEG thời gian thực.

Cách chạy:
  * Chạy thật trên Raspberry Pi 4:
        python3 src/main.py
  * Chạy thử nghiệm trên Laptop (giả lập UART STM32, dùng webcam laptop):
        python src/main.py --mock-uart
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

import config
from oled_controller import OLEDController, get_local_ip
from robot_fsm import RobotFSM
from uart_bridge import STM32Bridge
from vision_tracker import VisionTracker
from web_server import create_web_app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hệ thống điều khiển Robot tự hành AMR trên Raspberry Pi 4 (HCMUTE)"
    )
    parser.add_argument(
        "--port",
        type=str,
        default=config.SERIAL_PORT,
        help="Cổng UART nối STM32 (ví dụ: /dev/ttyUSB0 hoặc COM5). Mặc định: tự động dò.",
    )
    parser.add_argument(
        "--mock-uart",
        action="store_true",
        help="Chạy chế độ giả lập UART (dùng khi test camera & giao diện Web trên Laptop).",
    )
    parser.add_argument(
        "--camera",
        type=int,
        default=config.CAMERA_INDEX,
        help="Chỉ số thiết bị Webcam (mặc định: 0).",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=config.WEB_HOST,
        help="Địa chỉ IP lắng nghe của Web Server (mặc định: 0.0.0.0).",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=config.WEB_PORT,
        help="Cổng HTTP của Web Server (mặc định: 5000).",
    )
    parser.add_argument(
        "--no-oled",
        action="store_true",
        help="Tắt luồng cập nhật màn hình OLED I2C.",
    )
    return parser.parse_args()


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("main")
    args = parse_args()

    uart = STM32Bridge(port=args.port, baudrate=config.SERIAL_BAUD, mock=args.mock_uart)
    vision = VisionTracker(camera_index=args.camera)
    fsm = RobotFSM(uart=uart, vision=vision)
    oled = OLEDController(uart=uart, fsm=fsm, enabled=not args.no_oled)

    shutting_down = threading.Event()

    def graceful_shutdown(signum, _frame):
        if shutting_down.is_set():
            return
        shutting_down.set()
        sig_name = signal.Signals(signum).name if isinstance(signum, int) else str(signum)
        log.warning("Nhận tín hiệu %s -> Đang phanh dừng động cơ và đóng các luồng an toàn...", sig_name)
        try:
            fsm.stop()
            uart.stop()
            vision.stop()
            oled.stop()
        finally:
            log.info("Đã dừng toàn bộ hệ thống AMR an toàn.")
            sys.exit(0)

    signal.signal(signal.SIGINT, graceful_shutdown)
    signal.signal(signal.SIGTERM, graceful_shutdown)

    log.info("================================================================")
    log.info(" KHỞI ĐỘNG HỆ THỐNG AMR VẬN CHUYỂN LINH KIỆN NỘI BỘ - HCMUTE")
    log.info("================================================================")
    uart.start()
    vision.start()
    fsm.start()
    oled.start()

    ip = get_local_ip()
    log.info("Giao diện Web điều hành sẵn sàng tại: http://%s:%d", ip, args.web_port)

    app = create_web_app(uart=uart, vision=vision, fsm=fsm, stop_event=shutting_down)
    try:
        app.run(host=args.host, port=args.web_port, threaded=True, use_reloader=False)
    finally:
        graceful_shutdown(signal.SIGTERM, None)


if __name__ == "__main__":
    main()
