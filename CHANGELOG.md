# Changelog

Mọi thay đổi đáng chú ý của HCMUS AutoWifi được ghi nhận tại đây.

## [1.2.1] - 2026-12-26

### Tính năng mới
- Thêm bộ kiểm tra và tự động cập nhật phiên bản mới kèm hiển thị phần trăm tải và log tiến trình.
- Tổ chức thư mục debug trong `debug_logs/` theo tên Wi-Fi và thời gian (`<SSID>_<YYYYMMDD_HHMMSS>`).

### Sửa & Tối ưu
- Sửa lỗi tự khởi động lại sau khi cập nhật bản `.exe` (dọn biến môi trường `_MEIPASS`/`_MEIPASS2` của PyInstaller và đợi tiến trình cũ thoát hẳn).
- Sửa lỗi `Combobox` trong Cài đặt bị nhảy giá trị khi cuộn chuột.
- Đưa mục `Cập nhật ứng dụng` lên đầu phần cài đặt kết nối và rút gọn nội dung hiển thị, log.

## [1.2.0] - 2026-12-26

### Tính năng mới
- Giải mã trực tiếp cổng React SPA của Wi-Mesh (`wifiInfo`, `/assets/config.json`, `/api-connect/check/`) và trích xuất đăng nhập `iWifiPro` (`wimesh.iwifipro.vn`) hoàn toàn qua HTTP.
- Thêm tùy chọn phương thức xác thực trong Cài đặt (`Song song HTTP & Trình duyệt`, `Thử HTTP trước, lỗi mới mở Trình duyệt`, `Chỉ HTTP`, `Chỉ Trình duyệt`).
- Thêm Chế độ Debug (`debug_mode`) xuất log và HTML/JS portal vào `debug_logs/`.
- Chia lại 4 nhóm trong tab Cài đặt, thay Spinbox bằng nút `−`/`+` dễ thao tác và thêm thanh cuộn cho mọi độ phân giải.

### Sửa & Tối ưu
- Chống Windows account lockout ở màn hình khóa: cô lập Edge (`--guest`, tắt auto-auth/HTTPS-First), dọn sạch cây tiến trình (`taskkill /F /T`), giới hạn số lần thử mỗi Wi-Fi rồi tự chuyển Wi-Fi khác.
- Ưu tiên Wi-Fi có mật khẩu đã lưu trước Wi-Fi mở khi tự động chuyển mạng.
- Sửa lỗi nhận nhầm `Đã ngắt kết nối` trên Windows tiếng Việt và bổ sung fallback probe (`gstatic`, `apple`, TLS `1.1.1.1:443`) tránh báo sai mất mạng.
- Ưu tiên PowerShell `Register-ScheduledTask` khi bật Task Scheduler để không dừng tác vụ khi dùng pin.

## [1.1.0] - 2026-11-13

### Tính năng mới
- Mạng mới: VinBus (ChilliSpot UAM), GS25, 7-Eleven (Cisco Meraki).
- Tự động quét và kết nối Wi-Fi mở xung quanh khi mất mạng.
- Tự động vượt cảnh báo SSL / Not Secure trên Edge/Chromium.
- Cấu hình tắt GPU và chống nghẽn timer nền ở chế độ headless.
- Tự động co giãn chiều cao cửa sổ vừa tab Cài đặt.
### Sửa & Tối ưu
- Sửa lỗi kẹt 99% tại màn hình xác thực Cisco Meraki.
- Làm gọn log và tinh gọn README.

## [1.0.2] - 2026-11-01
- Thêm hỗ trợ Wi-Fi Circle K.
- Tăng tốc độ kết nối và làm gọn log.

## [1.0.1] - 2026-10-29
- Tối ưu tốc độ đăng nhập AWING và dọn dẹp mã nguồn.

## [1.0.0] - 2026-10-26
- Bản phát hành đầu tiên: Tự động đăng nhập HCMUS, AWING, MikroTik, Wi-Mesh Rescue KTX Khu B.