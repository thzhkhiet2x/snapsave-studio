"""Security helpers: URL validation, SSRF guards, filename sanitization, and rate limiting."""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from collections import defaultdict, deque
from urllib.parse import quote, urlparse

# Allowed social media domains for extraction (public URLs only)
ALLOWED_MEDIA_DOMAINS: dict[str, tuple[str, ...]] = {
    "tiktok": (
        "tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
        "m.tiktok.com",
    ),
    "douyin": (
        "douyin.com",
        "v.douyin.com",
        "iesdouyin.com",
        "m.douyin.com",
    ),
    "facebook": (
        "facebook.com",
        "fb.watch",
        "fb.com",
    ),
}

# Allowed image/video CDN hosts for proxying & direct downloads (prevents SSRF)
ALLOWED_CDN_SUFFIXES: tuple[str, ...] = (
    # TikTok
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "tiktokcdn-eu.com",
    "tiktokcdn-in.com",
    "tiktokv.com",
    "byteoversea.com",
    "ttwstatic.com",
    "ibyteimg.com",
    "muscdn.com",
    "byteimg.com",
    "tiktok.com",
    # Douyin
    "douyin.com",
    "iesdouyin.com",
    "douyinpic.com",
    "douyinvod.com",
    "douyincdn.com",
    "snssdk.com",
    "amemv.com",
    "zjcdn.com",
    "ibytedtos.com",
    "pstatp.com",
    "ixigua.com",
    "bytedance.com",
    "bytegecko.com",
    "bytefcdn.com",
    # Facebook
    "fbcdn.net",
    "fbsbx.com",
    "facebook.com",
)

FORMAT_ID_RE = re.compile(r"^[a-zA-Z0-9._+\-/]+$")
URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")


def extract_first_url(raw_text: str) -> str:
    """Extract the first HTTP(S) URL from text (handles Douyin/TikTok/iOS Share Sheet caption + link)."""
    m = URL_IN_TEXT_RE.search(raw_text or "")
    return m.group(0).rstrip(".,;!?)") if m else (raw_text or "").strip()


def _host_matches(hostname: str, suffix: str) -> bool:
    host = hostname.lower().rstrip(".")
    suffix = suffix.lower().rstrip(".")
    return host == suffix or host.endswith("." + suffix)


def detect_platform(hostname: str) -> str | None:
    """Return platform key if hostname is in the allowed list, else None."""
    for platform, domains in ALLOWED_MEDIA_DOMAINS.items():
        if any(_host_matches(hostname, d) for d in domains):
            return platform
    return None


def _ensure_public_host(hostname: str) -> None:
    """Block literal private IPs and hosts resolving to non-global addresses."""
    try:
        ipaddress.ip_address(hostname)
        raise ValueError("Không hỗ trợ địa chỉ IP trực tiếp.")
    except ValueError as exc:
        if "Không hỗ trợ" in str(exc):
            raise

    try:
        addr_infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"Không thể phân giải tên miền: {hostname}") from exc

    if not addr_infos:
        raise ValueError(f"Không tìm thấy địa chỉ cho tên miền: {hostname}")

    for info in addr_infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if not ip_obj.is_global:
            raise ValueError("Tên miền trỏ đến địa chỉ nội bộ không được phép.")


def validate_media_url(raw_url: str) -> tuple[str, str]:
    """Validate and normalize a user-submitted social media URL (or text containing one).

    Returns (clean_url, platform_key).
    """
    if not raw_url or not isinstance(raw_url, str):
        raise ValueError("Vui lòng nhập đường dẫn video hoặc ảnh.")

    url = extract_first_url(raw_url)
    if len(url) > 2048:
        raise ValueError("Đường dẫn quá dài.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Đường dẫn phải bắt đầu bằng http:// hoặc https://.")

    if not parsed.hostname:
        raise ValueError("Đường dẫn không hợp lệ.")

    if parsed.username or parsed.password:
        raise ValueError("Đường dẫn không được chứa thông tin đăng nhập.")

    if parsed.port not in (None, 80, 443):
        raise ValueError("Cổng kết nối không được hỗ trợ.")

    platform = detect_platform(parsed.hostname)
    if not platform:
        raise ValueError(
            "Nền tảng chưa được hỗ trợ. Hiện hỗ trợ TikTok, Douyin và Facebook."
        )

    _ensure_public_host(parsed.hostname)
    return url, platform


def validate_cdn_image_url(raw_url: str) -> str:
    """Validate a CDN URL before proxying or downloading media."""
    if not raw_url or not isinstance(raw_url, str):
        raise ValueError("Đường dẫn ảnh không hợp lệ.")

    url = raw_url.strip()
    if len(url) > 4096:
        raise ValueError("Đường dẫn ảnh quá dài.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Đường dẫn ảnh không hợp lệ.")

    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("Đường dẫn ảnh không được phép.")

    if not any(_host_matches(parsed.hostname, s) for s in ALLOWED_CDN_SUFFIXES):
        raise ValueError("Nguồn media không nằm trong danh sách CDN được phép.")

    _ensure_public_host(parsed.hostname)
    return url


def validate_public_http_url(raw_url: str) -> str:
    """Validate an external HTTPS/HTTP URL (blocks private/internal hosts)."""
    if not raw_url or not isinstance(raw_url, str):
        raise ValueError("Đường dẫn tải về không hợp lệ.")

    url = raw_url.strip()
    if len(url) > 4096:
        raise ValueError("Đường dẫn tải về quá dài.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Đường dẫn tải về không hợp lệ.")

    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("Đường dẫn tải về không được phép.")

    _ensure_public_host(parsed.hostname)
    return url


def validate_format_id(format_id: str | None) -> str | None:
    """Ensure format_id contains only safe characters."""
    if not format_id:
        return None
    cleaned = format_id.strip()
    if len(cleaned) > 64 or not FORMAT_ID_RE.match(cleaned):
        raise ValueError("Mã định dạng không hợp lệ.")
    return cleaned


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """Create a filesystem-safe filename preserving readable characters."""
    if not name:
        return "media"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or "media"


def build_content_disposition(filename: str) -> str:
    """Build RFC 5987 Content-Disposition header with safe ASCII fallback."""
    ascii_fallback = re.sub(r"[^a-zA-Z0-9._ -]", "_", filename).strip(" .") or "download"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


class RateLimiter:
    """Thread-safe sliding window rate limiter keyed by client IP."""

    def __init__(self, max_requests: int = 30, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            dq = self._hits[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0
