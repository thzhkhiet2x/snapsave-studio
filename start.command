#!/bin/zsh
set -e

# Chuyển đến thư mục dự án
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

# Lưu môi trường ảo ở ~/.cache để tránh iCloud đồng bộ hàng nghìn file thư viện
VENV_DIR="$HOME/.cache/snapsave-studio-venv"

echo "=========================================="
echo "   SnapSave Studio — Khởi chạy máy chủ    "
echo "=========================================="

# Tìm Python 3 thực sự (tránh shim /usr/bin/python3 khi chưa cài Xcode CLT)
PYTHON_BIN=""
for candidate in \
  "/opt/homebrew/bin/python3" \
  "/usr/local/bin/python3" \
  "/Library/Frameworks/Python.framework/Versions/Current/bin/python3" \
  "$(command -v python3 2>/dev/null || true)"; do
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    if "$candidate" -c "import sys; assert sys.version_info >= (3, 10)" >/dev/null 2>&1; then
      PYTHON_BIN="$candidate"
      break
    fi
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo ""
  echo "[!] Máy chưa có Python 3.10+."
  echo "    Cách cài nhanh nhất trên Mac:"
  echo "    1. Tải bản cài đặt từ https://www.python.org/downloads/macos/"
  echo "    2. Mở file .pkg và bấm Next vài bước là xong."
  echo "    3. Sau đó nhấp đúp lại vào file start.command này."
  echo ""
  read -r "?Nhấn Enter để đóng..."
  exit 1
fi

echo "[+] Dùng Python: $PYTHON_BIN"

if [ ! -d "$VENV_DIR" ]; then
  echo "[+] Tạo môi trường Python tại $VENV_DIR..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

echo "[+] Kiểm tra & cài đặt thư viện..."
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
"$VENV_DIR/bin/pip" install --quiet -r "$PROJECT_DIR/requirements.txt"

if command -v ffmpeg >/dev/null 2>&1; then
  echo "[+] Đã phát hiện FFmpeg (hỗ trợ ghép Full HD & xuất MP3)."
else
  echo "[i] Chưa có FFmpeg — vẫn tải tốt video gốc & âm thanh M4A."
fi

echo ""
echo "[+] Đang mở trình duyệt tại http://127.0.0.1:8000 ..."
echo "    (Nhấn Ctrl+C tại cửa sổ này để tắt máy chủ)"
echo ""

(sleep 2 && open "http://127.0.0.1:8000") &

exec "$VENV_DIR/bin/uvicorn" app.main:app --host 127.0.0.1 --port 8000
