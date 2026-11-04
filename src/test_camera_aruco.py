"""
================================================================================
CHƯƠNG TRÌNH TEST WEBCAM LOGITECH C270 & NHẬN DIỆN MỐC ARUCO
Đề tài: Robot tự hành vận chuyển linh kiện nội bộ (Đồ án 2 - HCMUTE)
Sinh viên: Chống Định Khang - Phạm Trung Kiên
Môi trường: Raspberry Pi 4 (Debian Bookworm / Python 3.11) hoặc PC/Laptop
================================================================================
"""

import sys
import time
import numpy as np
import cv2

# Tự động cấu hình chuẩn UTF-8 để không bị lỗi font trên console Windows (cp1252)
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')

# ==============================================================================
# 1. CẤU HÌNH THÔNG SỐ HỆ THỐNG (TỰ ĐỘNG THEO THIẾT BỊ)
# ==============================================================================
CAMERA_INDEX = 0

if sys.platform.startswith("linux"):
    # Cấu hình chuẩn 720p 16:9 cho Webcam Logitech C270 trên Raspberry Pi 4
    TARGET_WIDTH  = 1280
    TARGET_HEIGHT = 720
else:
    # Trên Laptop: Đặt chuẩn 1440p (2K) để mở trọn 100% cảm biến góc rộng của Laptop!
    TARGET_WIDTH  = 2560
    TARGET_HEIGHT = 1440

TARGET_FPS = 30

# Sử dụng từ điển ArUco DICT_4X4_50 (4x4 bit, tối đa 50 ID từ 0 đến 49)
ARUCO_DICT_TYPE = cv2.aruco.DICT_4X4_50

# ==============================================================================
# 2. KHỞI TẠO BỘ NHẬN DIỆN ARUCO (TƯƠNG THÍCH MỌI BẢN OPENCV 4.x & 5.x)
# ==============================================================================
aruco_dict = cv2.aruco.getPredefinedDictionary(ARUCO_DICT_TYPE)

# Kiểm tra cú pháp phiên bản OpenCV
has_aruco_detector = hasattr(cv2.aruco, "ArucoDetector")

if has_aruco_detector:
    # Cú pháp chuẩn mới (OpenCV >= 4.7 & OpenCV 5.x trên Bookworm)
    parameters = cv2.aruco.DetectorParameters()
    detector = cv2.aruco.ArucoDetector(aruco_dict, parameters)
else:
    # Cú pháp cũ (OpenCV <= 4.6)
    parameters = cv2.aruco.DetectorParameters_create()
    detector = None

def detect_markers_compat(gray_frame):
    """Hàm bọc giúp chạy tương thích 100% trên mọi phiên bản OpenCV."""
    if has_aruco_detector:
        return detector.detectMarkers(gray_frame)
    else:
        return cv2.aruco.detectMarkers(gray_frame, aruco_dict, parameters=parameters)

# ==============================================================================
# 3. MỞ VÀ TỐI ƯU HÓA LUỒNG WEBCAM LOGITECH C270
# ==============================================================================
# Trên Linux/Raspberry Pi ưu tiên backend V4L2 và codec MJPG để đạt 30 FPS
# Trên Windows ưu tiên backend CAP_DSHOW để mở camera tức thì không bị delay
def open_camera_cross_platform(preferred_index=0):
    """Tự động mở Camera tương thích cả Windows (Laptop) lẫn Linux (Raspberry Pi)."""
    indices_to_try = [preferred_index, 0, 1, 2] if preferred_index not in [0, 1] else [preferred_index, 1 if preferred_index == 0 else 0]
    
    for idx in indices_to_try:
        print(f"[INFO] Đang thử kết nối Camera tại index {idx}...")
        if sys.platform.startswith("linux"):
            c = cv2.VideoCapture(idx, cv2.CAP_V4L2)
            c.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc('M', 'J', 'P', 'G'))
        elif sys.platform.startswith("win"):
            c = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
        else:
            c = cv2.VideoCapture(idx)

        c.set(cv2.CAP_PROP_FRAME_WIDTH, TARGET_WIDTH)
        c.set(cv2.CAP_PROP_FRAME_HEIGHT, TARGET_HEIGHT)
        c.set(cv2.CAP_PROP_FPS, TARGET_FPS)

        # Kiểm tra đọc thử 1 frame
        if c.isOpened():
            ret, test_frame = c.read()
            if ret and test_frame is not None:
                print(f"[THÀNH CÔNG] Đã nhận diện Camera tại index {idx} ({'Linux V4L2' if sys.platform.startswith('linux') else 'Windows DSHOW'})!")
                return c
            c.release()

    return None

cap = open_camera_cross_platform(CAMERA_INDEX)

if cap is None:
    print(f"\n[LỖI] Không thể kết nối với bất kỳ Camera nào!")
    print("[GỢI Ý] Nếu đang dùng Laptop có sẵn Webcam, hãy đảm bảo Windows không bị chặn quyền Camera.")
    print("        Nếu đang cắm Logitech C270, hãy thử rút ra cắm lại vào cổng USB khác.")
    sys.exit(1)

# Đọc kích thước thực tế từ phần cứng Camera mở được
ACTUAL_WIDTH = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or TARGET_WIDTH
ACTUAL_HEIGHT = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or TARGET_HEIGHT
CENTER_X = ACTUAL_WIDTH // 2
CENTER_Y = ACTUAL_HEIGHT // 2
print(f"[INFO] Độ phân giải hoạt động: {ACTUAL_WIDTH}x{ACTUAL_HEIGHT} (Tâm: {CENTER_X}, {CENTER_Y})")
print("[INFO] Camera đã sẵn sàng! Nhấn phím 'q' trên cửa sổ video để thoát.")

# Cấu hình cửa sổ hiển thị linh hoạt (WINDOW_NORMAL giúp hình ảnh 1440p vừa khít màn hình không bị tràn)
WINDOW_NAME = "ROBOT AMR - ARUCO TRACKING (Nhan Q de thoat)"
cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
cv2.resizeWindow(WINDOW_NAME, 1280, 720)

# Biến đếm FPS
fps_counter = 0
fps_display = 0.0
fps_timer = time.time()

# ==============================================================================
# 4. VÒNG LẶP XỬ LÝ HÌNH ẢNH THỜI GIAN THỰC (REAL-TIME LOOP)
# ==============================================================================
try:
    while True:
        ret, frame = cap.read()
        if not ret or frame is None:
            print("[CẢNH BÁO] Không nhận được frame từ camera!")
            time.sleep(0.05)
            continue

        # 4.1. Tính FPS thực tế
        fps_counter += 1
        current_time = time.time()
        if current_time - fps_timer >= 1.0:
            fps_display = fps_counter / (current_time - fps_timer)
            fps_counter = 0
            fps_timer = current_time

        # 4.2. Chuyển ảnh xám để tối ưu tốc độ nhận diện
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        # 4.3. Quét mốc ArUco
        corners, ids, rejected = detect_markers_compat(gray)

        # 4.4. Vẽ tâm ngắm chuẩn ở giữa màn hình (Crosshair màu vàng)
        cv2.line(frame, (CENTER_X - 25, CENTER_Y), (CENTER_X + 25, CENTER_Y), (0, 255, 255), 2)
        cv2.line(frame, (CENTER_X, CENTER_Y - 25), (CENTER_X, CENTER_Y + 25), (0, 255, 255), 2)
        cv2.circle(frame, (CENTER_X, CENTER_Y), 3, (0, 255, 255), -1)

        # 4.5. XỬ LÝ VÀ VẼ KẾT QUẢ NHẬN DIỆN LÊN GÓC TRÁI (BẢNG THÔNG BÁO LỚN RÕ RÀNG)
        if ids is not None and len(ids) > 0:
            # --- TRƯỜNG HỢP: ĐÃ NHẬN DIỆN ĐƯỢC MỐC ---
            cv2.aruco.drawDetectedMarkers(frame, corners, ids)

            # Lấy an toàn ID mốc (bất kể định dạng 1D hay 2D của phiên bản OpenCV)
            flat_ids = np.array(ids).flatten()
            marker_id = int(flat_ids[0])

            # Chuyển đổi an toàn 4 góc mốc về ma trận (4, 2)
            pts = np.array(corners[0]).reshape(-1, 2)
            cx = int(np.mean(pts[:, 0]))
            cy = int(np.mean(pts[:, 1]))
            width_px = int(np.linalg.norm(pts[0] - pts[1]))
            e_norm = (cx - CENTER_X) / float(CENTER_X)

            # Vẽ vector chỉ hướng từ tâm xe tới mốc
            cv2.circle(frame, (cx, cy), 6, (0, 0, 255), -1)
            cv2.line(frame, (CENTER_X, CENTER_Y), (cx, cy), (0, 0, 255), 2)

            # Xác định lệnh lái
            if e_norm < -0.10:
                action_str = "RE TRAI (<-)"
                action_col = (0, 165, 255) # Cam
            elif e_norm > 0.10:
                action_str = "RE PHAI (->)"
                action_col = (0, 165, 255)
            else:
                action_str = "DI THANG (OK)"
                action_col = (0, 255, 0)   # Xanh lá

            # BẢNG THÔNG BÁO GÓC TRÁI MÀU XANH LÁ RẤT DỄ THẤY
            # Vẽ nền hộp trạng thái
            cv2.rectangle(frame, (10, 10), (370, 145), (20, 20, 20), -1)
            cv2.rectangle(frame, (10, 10), (370, 145), (0, 255, 0), 3) # Viền xanh lá dày 3px

            # Thanh tiêu đề trạng thái (NỀN XANH LÁ NỔI BẬT)
            cv2.rectangle(frame, (10, 10), (370, 42), (0, 180, 0), -1)
            cv2.putText(frame, f"[ OK ] DA TIM THAY MOC ARUCO!", (20, 33),
                        cv2.FONT_HERSHEY_DUPLEX, 0.65, (255, 255, 255), 2)

            # Chi tiết thông số
            cv2.putText(frame, f"MA SO MOC (ID) : {marker_id}", (20, 68),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
            cv2.putText(frame, f"KICH THUOC     : {width_px} px  (FPS: {fps_display:.1f})", (20, 93),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
            cv2.putText(frame, f"SAI SO LECH    : {e_norm:+.2f}  [{action_str}]", (20, 123),
                        cv2.FONT_HERSHEY_DUPLEX, 0.55, action_col, 2)

            # In ra Terminal mỗi giây 1 lần để xem được cả trên cửa sổ gõ lệnh
            if current_time - fps_timer < 0.05:
                print(f"[DA TIM THAY] ID={marker_id} | Toa do=({cx},{cy}) | Kich thuoc={width_px}px | Sai so={e_norm:+.2f} -> {action_str}")

        else:
            # --- TRƯỜNG HỢP: CHƯA THẤY MỐC (BẢNG ĐỎ CẢNH BÁO) ---
            cv2.rectangle(frame, (10, 10), (370, 85), (20, 20, 20), -1)
            cv2.rectangle(frame, (10, 10), (370, 85), (0, 0, 255), 3) # Viền đỏ dày

            # Thanh tiêu đề ĐỎ
            cv2.rectangle(frame, (10, 10), (370, 42), (0, 0, 200), -1)
            cv2.putText(frame, f"[ ! ] CHUA THAY MOC NAO", (20, 33),
                        cv2.FONT_HERSHEY_DUPLEX, 0.65, (255, 255, 255), 2)

            cv2.putText(frame, f"Dang quet tu dien DICT_4X4_50...", (20, 68),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.52, (200, 200, 200), 1)

        # 4.6. Hiển thị hình ảnh
        cv2.imshow(WINDOW_NAME, frame)

        # Thoát khi nhấn phím 'q' hoặc 'ESC'
        key = cv2.waitKey(1) & 0xFF
        if key == ord('q') or key == 27:
            break

except KeyboardInterrupt:
    print("\n[INFO] Người dùng ngắt chương trình (Ctrl+C).")

finally:
    # Dọn dẹp tài nguyên
    cap.release()
    cv2.destroyAllWindows()
    print("[INFO] Đã giải phóng Camera và đóng cửa sổ thành công.")
