# SnapSave Studio — Web Tải Ảnh & Video Không Watermark

Ứng dụng web tự host (self-hosted) giúp xem trước và tải ảnh/video **công khai (Public)** từ **TikTok, Instagram, Facebook** (và hỗ trợ thêm Threads, YouTube, X) với bản gốc sạch watermark.

## Tính năng chính
- **Video gốc sạch watermark:** Tự động ưu tiên luồng MP4 không watermark (H.264/HD) từ TikTok, Reels, Facebook Watch.
- **Tách âm thanh:** Tải riêng MP3 (nếu có FFmpeg) hoặc M4A gốc.
- **Tải ảnh & album nhiều ảnh:** Nhận diện bài đăng ảnh / carousel (Instagram, TikTok Photo Mode, Facebook), tải lẻ từng tấm hoặc nén tất cả thành `.zip`.
- **An toàn & gọn nhẹ:** Kiểm tra tên miền hợp lệ, chặn SSRF, giới hạn tốc độ (rate limit), tự động dọn tệp tạm ngay sau khi tải xong.
- **Lịch sử cục bộ:** Lưu 9 link phân tích gần nhất trong trình duyệt để mở lại nhanh.

## Cấu trúc thư mục
```text
social-media-downloader/
├── app/
│   ├── main.py          # FastAPI server & các API endpoints
│   ├── extractor.py     # Xử lý trích xuất & tải bằng yt-dlp + gallery-dl
│   └── security.py      # Kiểm tra URL, chống SSRF, rate limit, chuẩn hóa tên file
├── static/
│   ├── index.html       # Giao diện web
│   ├── styles.css       # Giao diện tối hiện đại (responsive)
│   └── app.js           # Tương tác frontend & lịch sử tải
├── requirements.txt
├── start.command        # Nhấp đúp để chạy nhanh trên macOS
├── Dockerfile
└── docker-compose.yml
```

## Cách chạy nhanh trên macOS

### Bước 1: Cài Python (chỉ cần làm 1 lần nếu máy chưa có)
Tải bản cài đặt chính thức cho macOS tại: https://www.python.org/downloads/macos/ và mở file `.pkg` để cài.

*(Tùy chọn — khuyến nghị)* Cài thêm **FFmpeg** (qua Homebrew: `brew install ffmpeg`) để ghép video Full HD tách tiếng và chuyển âm thanh sang MP3 192kbps. Nếu chưa cài FFmpeg, web vẫn tải tốt video MP4 gốc không watermark và âm thanh M4A.

### Bước 2: Khởi chạy web
- **Cách 1 (Nhanh nhất):** Nhấp đúp vào file `start.command` trong thư mục dự án. Script sẽ tự tạo môi trường Python tại `~/.cache/snapsave-studio-venv` (không làm nặng iCloud), cài thư viện và tự mở trình duyệt tại `http://127.0.0.1:8000`.
- **Cách 2 (Qua Terminal):**
  ```bash
  cd "/Users/thanhkhiet/Library/Mobile Documents/com~apple~CloudDocs/Dự án AI/social-media-downloader"
  ./start.command
  ```

> **Mẹo cập nhật định kỳ:** Các nền tảng mạng xã hội thường xuyên thay đổi cấu trúc. Nếu một nền tảng bị lỗi khi lấy link, hãy cập nhật `yt-dlp` và `gallery-dl`:
> ```bash
> ~/.cache/snapsave-studio-venv/bin/pip install -U yt-dlp gallery-dl
> ```

## Triển khai online (VPS / Railway / Render / Docker)
Dự án đã có sẵn `Dockerfile` và `docker-compose.yml` (tích hợp sẵn Python 3.12 + FFmpeg):
```bash
docker compose up -d --build
```
Sau đó truy cập cổng `8000` (có thể gắn thêm tên miền & HTTPS qua Nginx / Caddy / Cloudflare Tunnel).

## Lưu ý bản quyền & phạm vi sử dụng
Công cụ này chỉ hỗ trợ nội dung **công khai**, không vượt qua tài khoản riêng tư hay nội dung có bảo vệ DRM. Vui lòng tôn trọng bản quyền tác giả và điều khoản sử dụng của các nền tảng.
