"""Media metadata extraction & download helpers using yt-dlp, gallery-dl, and public embeds."""

from __future__ import annotations

import html
import json
import mimetypes
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import yt_dlp

from .security import (
    sanitize_filename,
    validate_cdn_image_url,
    validate_format_id,
    validate_media_url,
)

HAS_FFMPEG: bool = bool(shutil.which("ffmpeg"))

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".heic")
AUDIO_ONLY_EXTENSIONS = ("m4a", "mp3", "aac", "opus", "ogg", "wav", "flac", "weba")
MAX_IMAGE_BYTES = 25 * 1024 * 1024  # 25 MB per image
MAX_DIRECT_VIDEO_BYTES = 200 * 1024 * 1024  # 200 MB cap for direct embed stream

META_TAG_RE = re.compile(
    r'<meta\s+[^>]*?(?:property|name)=["\']([^"\']+)["\'][^>]*?content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
META_TAG_REV_RE = re.compile(
    r'<meta\s+[^>]*?content=["\']([^"\']+)["\'][^>]*?(?:property|name)=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
IG_SHORTCODE_RE = re.compile(
    r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


@dataclass
class FormatOption:
    format_id: str
    label: str
    ext: str
    media_type: str  # "video" | "audio"
    height: int | None = None
    filesize: int | None = None
    has_audio: bool = True
    codec: str = ""
    no_watermark: bool = True


@dataclass
class ImageItem:
    url: str
    ext: str = "jpg"
    width: int | None = None
    height: int | None = None


@dataclass
class MediaAnalysis:
    platform: str
    url: str
    title: str
    author: str = ""
    thumbnail: str = ""
    duration: int | None = None
    has_ffmpeg: bool = HAS_FFMPEG
    formats: list[FormatOption] = field(default_factory=list)
    images: list[ImageItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_watermarked(fmt: dict[str, Any]) -> bool:
    """Detect formats explicitly marked as watermarked by yt-dlp extractors."""
    fid = str(fmt.get("format_id") or "").lower()
    note = str(fmt.get("format_note") or "").lower()
    desc = str(fmt.get("format") or "").lower()
    if "watermark" in fid or "watermark" in note or "watermark" in desc:
        return True
    if fid.startswith("download_addr"):
        return True
    return False


def _is_video_format(fmt: dict[str, Any]) -> bool:
    """Return True if format is a video stream (including unknown vcodec progressive MP4 like Facebook sd/hd)."""
    if not fmt.get("url"):
        return False
    protocol = str(fmt.get("protocol") or "").lower()
    if protocol in ("mhtml", "storyboard"):
        return False

    vcodec = fmt.get("vcodec")
    if vcodec == "none":
        return False

    ext = str(fmt.get("ext") or "").lower()
    if vcodec is None and ext in AUDIO_ONLY_EXTENSIONS:
        return False

    return True


def _has_audio_track(fmt: dict[str, Any]) -> bool:
    """Return True if format includes audio (acodec None usually means progressive video+audio)."""
    return fmt.get("acodec") != "none"


def _pick_thumbnail(info: dict[str, Any]) -> str:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb
    thumbs = info.get("thumbnails") or []
    for item in reversed(thumbs):
        u = item.get("url")
        if isinstance(u, str) and u.startswith(("http://", "https://")):
            return u
    return ""


def _codec_label(vcodec: str) -> str:
    vc = (vcodec or "").lower()
    if vc.startswith("avc") or "h264" in vc:
        return "H.264"
    if vc.startswith(("hev", "hvc", "bytevc1")) or "265" in vc:
        return "H.265"
    if vc.startswith("vp9"):
        return "VP9"
    if vc.startswith("av01"):
        return "AV1"
    return ""


def _resolve_share_url(url: str, platform: str) -> str:
    """Resolve mobile short/share redirect URLs (vt.tiktok.com, instagram.com/share/, facebook.com/share/, fb.watch).

    Validates every redirect hop against the allowed social domains and stops before login pages.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()

    needs_resolve = (
        "/share/" in path
        or host.startswith(("vt.tiktok.", "vm.tiktok."))
        or host in ("fb.watch", "instagr.am")
    )

    resolved = url
    if needs_resolve:
        current = url
        try:
            with httpx.Client(follow_redirects=False, timeout=10.0) as client:
                for _ in range(5):
                    validate_media_url(current)
                    resp = client.get(
                        current,
                        headers={
                            "User-Agent": BROWSER_USER_AGENT,
                            "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
                        },
                    )
                    if resp.is_redirect and resp.headers.get("location"):
                        nxt = str(resp.url.join(resp.headers["location"]))
                        nxt_path = urlparse(nxt).path.lower()
                        if any(k in nxt_path for k in ("/accounts/login", "/login", "/checkpoint")):
                            if platform == "instagram":
                                next_vals = parse_qs(urlparse(nxt).query).get("next") or []
                                if next_vals:
                                    candidate = unquote(next_vals[0])
                                    if candidate.startswith("/"):
                                        candidate = "https://www.instagram.com" + candidate
                                    m_next = IG_SHORTCODE_RE.search(candidate)
                                    if m_next:
                                        kind = "reel" if "/reel" in candidate.lower() else "p"
                                        resolved = f"https://www.instagram.com/{kind}/{m_next.group(1)}/"
                            break
                        validate_media_url(nxt)
                        current = nxt
                        resolved = nxt
                        continue
                    break
        except (httpx.HTTPError, ValueError):
            pass

    # Clean canonical Instagram post/reel URL (removes noisy mobile ?igsh=... params)
    if platform == "instagram":
        match = IG_SHORTCODE_RE.search(resolved)
        if match:
            shortcode = match.group(1)
            kind = "reel" if "/reel" in resolved.lower() else "p"
            return f"https://www.instagram.com/{kind}/{shortcode}/"

    return resolved


def _extract_video_formats(info: dict[str, Any]) -> list[FormatOption]:
    """Build clean, deduplicated video & audio download options preferring non-watermarked streams."""
    raw_formats = info.get("formats") or []
    if not raw_formats and info.get("url"):
        raw_formats = [info]

    video_candidates = [f for f in raw_formats if _is_video_format(f)]

    # Prefer non-watermarked streams if any exist
    non_wm = [f for f in video_candidates if not _is_watermarked(f)]
    pool = non_wm if non_wm else video_candidates

    # If FFmpeg is missing, prefer progressive streams (video + audio together)
    if not HAS_FFMPEG:
        progressive = [f for f in pool if _has_audio_track(f)]
        if progressive:
            pool = progressive

    grouped: dict[tuple[int, str], dict[str, Any]] = {}
    for fmt in pool:
        height = int(fmt.get("height") or 0)
        fid = str(fmt.get("format_id") or "")
        ext = str(fmt.get("ext") or "mp4").lower()
        vcodec = str(fmt.get("vcodec") or "").lower()
        has_audio = _has_audio_track(fmt)
        is_mp4 = ext == "mp4"
        is_h264 = vcodec.startswith("avc") or "h264" in vcodec
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)

        group_key = (height, "" if height > 0 else fid.lower())

        score = (
            1 if not _is_watermarked(fmt) else 0,
            1 if has_audio else 0,
            1 if is_mp4 else 0,
            1 if is_h264 else 0,
            tbr,
        )

        prev = grouped.get(group_key)
        if prev is None or score > prev["_score"]:
            grouped[group_key] = {**fmt, "_score": score}

    def sort_key(item: tuple[tuple[int, str], dict[str, Any]]) -> tuple[int, int, float]:
        (height, tag), fmt = item
        hd_bonus = 1 if "hd" in tag else 0
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)
        return (height, hd_bonus, tbr)

    options: list[FormatOption] = []
    for (height, _), fmt in sorted(grouped.items(), key=sort_key, reverse=True):
        fid = str(fmt.get("format_id") or "")
        if not fid:
            continue
        has_audio = _has_audio_track(fmt)
        if not has_audio and not HAS_FFMPEG:
            continue

        note = str(fmt.get("format_note") or "").strip()
        if height > 0:
            quality_tag = f"{height}p"
            if height >= 1080:
                quality_tag += " Full HD"
            elif height >= 720:
                quality_tag += " HD"
        elif "hd" in fid.lower() or "hd" in note.lower():
            quality_tag = "HD"
        elif "sd" in fid.lower() or "sd" in note.lower():
            quality_tag = "SD"
        else:
            quality_tag = note or "Video gốc"

        codec = _codec_label(str(fmt.get("vcodec") or ""))
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        no_wm = not _is_watermarked(fmt)
        wm_suffix = " (Không watermark)" if no_wm else ""

        options.append(
            FormatOption(
                format_id=fid,
                label=f"MP4 {quality_tag}{wm_suffix}",
                ext="mp4" if (HAS_FFMPEG or fmt.get("ext") == "mp4") else str(fmt.get("ext") or "mp4"),
                media_type="video",
                height=height or None,
                filesize=int(size) if size else None,
                has_audio=has_audio or HAS_FFMPEG,
                codec=codec,
                no_watermark=no_wm,
            )
        )

    if not options and pool:
        options.append(
            FormatOption(
                format_id="best_nowm",
                label="MP4 Chất lượng cao nhất (Không watermark)",
                ext="mp4",
                media_type="video",
                no_watermark=True,
            )
        )

    has_any_audio = any(_has_audio_track(f) for f in raw_formats)
    if has_any_audio or options:
        audio_ext = "mp3" if HAS_FFMPEG else "m4a"
        audio_label = "MP3 Âm thanh (192kbps)" if HAS_FFMPEG else "M4A Âm thanh gốc"
        options.append(
            FormatOption(
                format_id="audio_best",
                label=audio_label,
                ext=audio_ext,
                media_type="audio",
                has_audio=True,
                codec=audio_ext.upper(),
                no_watermark=True,
            )
        )

    return options[:8]


def _extract_images_with_gallery_dl(url: str) -> tuple[list[ImageItem], str, str]:
    """Use gallery-dl --dump-json to extract public image URLs (Instagram/Facebook/TikTok photos)."""
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "gallery_dl",
                "--dump-json",
                "--no-download",
                "--range",
                "1-30",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return [], "", ""

    if proc.returncode != 0 or not proc.stdout.strip():
        return [], "", ""

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return [], "", ""

    images: list[ImageItem] = []
    seen_urls: set[str] = set()
    title = ""
    author = ""

    if not isinstance(payload, list):
        return [], "", ""

    for entry in payload:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        code = entry[0]
        if code == 2 and isinstance(entry[1], dict):
            meta = entry[1]
            title = title or str(meta.get("description") or meta.get("title") or meta.get("post_text") or "")
            if not author:
                raw_author = meta.get("author")
                if meta.get("username"):
                    author = str(meta["username"])
                elif isinstance(raw_author, dict) and raw_author.get("name"):
                    author = str(raw_author["name"])
                elif raw_author:
                    author = str(raw_author)
        elif code == 3 and len(entry) >= 3 and isinstance(entry[1], str):
            img_url = entry[1]
            meta = entry[2] if isinstance(entry[2], dict) else {}
            ext = str(meta.get("extension") or "").lower().lstrip(".")
            path_lower = urlparse(img_url).path.lower()
            is_img = ext in ("jpg", "jpeg", "png", "webp", "heic") or any(
                path_lower.endswith(e) for e in IMAGE_EXTENSIONS
            )
            if not is_img or img_url in seen_urls:
                continue
            try:
                validate_cdn_image_url(img_url)
            except ValueError:
                continue
            seen_urls.add(img_url)
            images.append(
                ImageItem(
                    url=img_url,
                    ext=ext or "jpg",
                    width=meta.get("width") if isinstance(meta.get("width"), int) else None,
                    height=meta.get("height") if isinstance(meta.get("height"), int) else None,
                )
            )
            title = title or str(meta.get("description") or meta.get("title") or "")
            if not author:
                author = str(meta.get("username") or meta.get("fullname") or "")

    return images, title.strip(), author.strip()


def _unescape_ig_url(raw: str) -> str:
    """Decode JSON-escaped / HTML-escaped CDN URLs from Instagram public embed HTML."""
    s = raw.replace("\\/", "/").replace("\\u0026", "&").replace("\\u0025", "%")
    return html.unescape(s).strip()


def _parse_ig_context_json(body: str) -> dict[str, Any]:
    """Parse Instagram's double-encoded contextJSON inside /embed/captioned/ HTML."""
    m = re.search(r'"contextJSON"\s*:\s*"((?:\\.|[^"\\])*)"', body)
    if not m:
        return {}
    try:
        unescaped = json.loads(f'"{m.group(1)}"')
        data = json.loads(unescaped)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, TypeError):
        pass
    return {}


def _extract_instagram_public_embed(url: str) -> dict[str, Any]:
    """Read Instagram's official public embed page (/p/<shortcode>/embed/captioned/).

    Works strictly on public posts that Instagram allows embedding; private posts return no media.
    """
    match = IG_SHORTCODE_RE.search(url)
    if not match:
        return {}

    shortcode = match.group(1)
    embed_url = f"https://www.instagram.com/p/{shortcode}/embed/captioned/"

    try:
        resp = httpx.get(
            embed_url,
            follow_redirects=True,
            timeout=15.0,
            headers={
                "User-Agent": BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        if resp.status_code != 200:
            return {}
    except httpx.HTTPError:
        return {}

    body = resp.text
    images: list[ImageItem] = []
    seen_images: set[str] = set()
    video_url = ""
    thumbnail = ""
    title = ""
    author = ""
    is_single_video = False

    def add_image(raw_url: str) -> None:
        cleaned = _unescape_ig_url(raw_url)
        if not cleaned or cleaned in seen_images:
            return
        lower = cleaned.lower()
        if any(skip in lower for skip in ("rsrc.php", "s150x150", "profile_pic", "static.cdninstagram")):
            return
        try:
            validate_cdn_image_url(cleaned)
        except ValueError:
            return
        seen_images.add(cleaned)
        images.append(ImageItem(url=cleaned, ext="jpg"))

    def set_video(raw_url: str) -> None:
        nonlocal video_url
        if video_url or not raw_url:
            return
        cand = _unescape_ig_url(raw_url)
        try:
            validate_cdn_image_url(cand)
            video_url = cand
        except ValueError:
            pass

    # 1. Parse structured contextJSON (double-encoded JSON inside Instagram embed script)
    ctx_data = _parse_ig_context_json(body)
    media_obj = (
        ctx_data.get("context", {}).get("media")
        or ctx_data.get("gql_data", {}).get("shortcode_media")
        or {}
    )
    if isinstance(media_obj, dict) and media_obj:
        owner = media_obj.get("owner")
        if isinstance(owner, dict) and owner.get("username"):
            author = str(owner["username"])
        if isinstance(media_obj.get("caption"), str):
            title = media_obj["caption"].strip()
        elif isinstance(media_obj.get("edge_media_to_caption"), dict):
            cap_edges = media_obj["edge_media_to_caption"].get("edges") or []
            if cap_edges and isinstance(cap_edges[0], dict):
                title = str(cap_edges[0].get("node", {}).get("text") or "").strip()

        sidecar = media_obj.get("edge_sidecar_to_children")
        sidecar_edges = sidecar.get("edges") if isinstance(sidecar, dict) else None
        if isinstance(sidecar_edges, list) and sidecar_edges:
            for edge in sidecar_edges:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                if node.get("video_url"):
                    set_video(str(node["video_url"]))
                if node.get("display_url"):
                    add_image(str(node["display_url"]))
        else:
            if media_obj.get("video_url"):
                set_video(str(media_obj["video_url"]))
                is_single_video = True
            if media_obj.get("display_url"):
                disp = _unescape_ig_url(str(media_obj["display_url"]))
                try:
                    validate_cdn_image_url(disp)
                    thumbnail = disp
                except ValueError:
                    pass
                if not is_single_video:
                    add_image(disp)

    # 2. Fallback regex scan for unescaped or single-escaped JSON fields
    if not video_url:
        for raw_vid in re.findall(r'\\?"video_url\\?"\s*:\s*\\?"([^"\\]+(?:\\.[^"\\]*)*)\\?"', body):
            set_video(raw_vid.replace('\\"', '"'))
            if video_url:
                break

    if not images and not is_single_video:
        for raw_disp in re.findall(r'\\?"display_url\\?"\s*:\s*\\?"([^"\\]+(?:\\.[^"\\]*)*)\\?"', body):
            add_image(raw_disp.replace('\\"', '"'))

    # 3. Extract main EmbeddedMediaImage src from the public embed HTML
    if not images and not is_single_video:
        for img_tag in re.findall(r"<img\b[^>]*EmbeddedMediaImage[^>]*>", body, re.IGNORECASE):
            src_m = re.search(r"""src=["']([^"']+)["']""", img_tag)
            if src_m:
                add_image(src_m.group(1))

    if not thumbnail and images:
        thumbnail = images[0].url
    elif not thumbnail:
        for img_tag in re.findall(r"<img\b[^>]*EmbeddedMediaImage[^>]*>", body, re.IGNORECASE):
            src_m = re.search(r"""src=["']([^"']+)["']""", img_tag)
            if src_m:
                cand_t = _unescape_ig_url(src_m.group(1))
                try:
                    validate_cdn_image_url(cand_t)
                    thumbnail = cand_t
                    break
                except ValueError:
                    pass

    # 4. Extract username & caption from embed markup if still missing
    if not author:
        user_m = re.search(r'class="UsernameText"[^>]*>([^<]+)<', body)
        if user_m:
            author = html.unescape(user_m.group(1)).strip()

    if not title:
        cap_m = re.search(r'class="Caption"[^>]*>(.*?)<div class="CaptionComments"', body, re.DOTALL)
        if cap_m:
            raw_cap = re.sub(r"<[^>]+>", " ", cap_m.group(1))
            raw_cap = re.sub(r"\s+", " ", html.unescape(raw_cap)).strip()
            if author and raw_cap.startswith(author):
                raw_cap = raw_cap[len(author):].strip()
            title = raw_cap

    return {
        "images": images,
        "video_url": video_url,
        "title": title,
        "author": author,
        "thumbnail": thumbnail,
    }


def _extract_public_opengraph(url: str) -> tuple[list[ImageItem], str]:
    """Lightweight fallback reading standard public OpenGraph og:image meta tags."""
    current_url = url
    resp: httpx.Response | None = None
    try:
        with httpx.Client(follow_redirects=False, timeout=12.0) as client:
            for _ in range(4):
                validate_media_url(current_url)
                resp = client.get(
                    current_url,
                    headers={
                        "User-Agent": BROWSER_USER_AGENT,
                        "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
                    },
                )
                if resp.is_redirect and resp.headers.get("location"):
                    current_url = str(resp.url.join(resp.headers["location"]))
                    continue
                break
        if resp is None or resp.status_code != 200 or "text/html" not in resp.headers.get("content-type", ""):
            return [], ""
    except (httpx.HTTPError, ValueError):
        return [], ""

    text = resp.text[:200_000]
    tags: dict[str, list[str]] = {}
    for key, val in META_TAG_RE.findall(text):
        tags.setdefault(key.lower(), []).append(html.unescape(val))
    for val, key in META_TAG_REV_RE.findall(text):
        tags.setdefault(key.lower(), []).append(html.unescape(val))

    title = (tags.get("og:title") or tags.get("twitter:title") or [""])[0].strip()
    images: list[ImageItem] = []
    seen: set[str] = set()

    for raw_img in tags.get("og:image", []) + tags.get("twitter:image", []):
        if not raw_img or raw_img in seen:
            continue
        lower_img = raw_img.lower()
        if any(skip in lower_img for skip in ("rsrc.php", "static.cdninstagram.com/rsrc", "fb_icon")):
            continue
        try:
            validate_cdn_image_url(raw_img)
        except ValueError:
            continue
        seen.add(raw_img)
        images.append(ImageItem(url=raw_img, ext="jpg"))

    return images, title


def _should_probe_images(url: str, platform: str, has_video: bool) -> bool:
    """Decide whether to also probe for photo/carousel extraction."""
    lower = url.lower()
    if not has_video:
        return True
    if platform == "tiktok" and "/photo/" in lower:
        return True
    if platform == "instagram" and "/p/" in lower:
        return True
    if platform == "facebook" and any(k in lower for k in ("/photo", "/posts/", "/share/p/", "story_fbid")):
        return True
    return False


def _format_user_error(platform: str, raw_error: str | None) -> str:
    """Convert raw extractor error into a clear Vietnamese message."""
    err_lower = (raw_error or "").lower()
    platform_label = platform.capitalize()

    if any(k in err_lower for k in ("login", "logged-in", "cookies", "rate-limit", "rate limit", "not granting access")):
        return (
            f"{platform_label} đang yêu cầu đăng nhập hoặc chặn IP máy chủ đám mây với đường dẫn này. "
            "Nếu đây là bài công khai, anh có thể thử chạy bản cục bộ trên máy Mac (start.command) "
            "hoặc thử lại bằng link trực tiếp của bài viết."
        )
    if "no video" in err_lower or "unsupported url" in err_lower:
        return (
            f"Không tìm thấy video/ảnh công khai ở đường dẫn {platform_label} này. "
            "Hãy đảm bảo bài viết ở chế độ Công khai (Public) và copy đúng link bài viết/Reels."
        )
    if "private" in err_lower or "unavailable" in err_lower:
        return f"Nội dung {platform_label} này đang ở chế độ riêng tư hoặc đã bị gỡ."

    return (
        f"Không thể lấy nội dung từ đường dẫn {platform_label} này. "
        "Hãy kiểm tra lại bài viết có đang ở chế độ công khai (Public) hay không."
    )


def analyze_url(url: str, platform: str) -> MediaAnalysis:
    """Analyze a public social media URL and return preview metadata, video formats, and/or images."""
    if platform == "instagram" and "/stories/" in url.lower():
        raise ValueError(
            "Instagram Stories yêu cầu đăng nhập nên không thể tải công khai. "
            "Vui lòng dán link bài viết (Post) hoặc Reels công khai."
        )

    resolved_url = _resolve_share_url(url, platform)

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 2,
    }

    info: dict[str, Any] | None = None
    ydl_error: str | None = None

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            extracted = ydl.extract_info(resolved_url, download=False)
            if isinstance(extracted, dict):
                if extracted.get("_type") == "playlist" and extracted.get("entries"):
                    entries = [e for e in list(extracted["entries"])[:5] if isinstance(e, dict)]
                    if entries:
                        info = entries[0]
                else:
                    info = extracted
    except yt_dlp.utils.DownloadError as exc:
        ydl_error = str(exc)
    except Exception as exc:
        ydl_error = str(exc)

    formats: list[FormatOption] = []
    title = ""
    author = ""
    thumbnail = ""
    duration: int | None = None

    if info:
        formats = _extract_video_formats(info)
        title = str(info.get("title") or info.get("description") or "").strip()
        author = str(info.get("uploader") or info.get("creator") or info.get("channel") or "").strip()
        thumbnail = _pick_thumbnail(info)
        raw_dur = info.get("duration")
        if isinstance(raw_dur, (int, float)) and raw_dur > 0:
            duration = int(round(raw_dur))

    has_video = any(f.media_type == "video" for f in formats)
    images: list[ImageItem] = []

    if _should_probe_images(resolved_url, platform, has_video=has_video):
        g_images, g_title, g_author = _extract_images_with_gallery_dl(resolved_url)
        images = g_images
        if not title and g_title:
            title = g_title
        if not author and g_author:
            author = g_author
        if not thumbnail and images:
            thumbnail = images[0].url

        # Instagram official public embed fallback (great for public photos, carousels & Reels on cloud IPs)
        if platform == "instagram" and (not has_video or not images):
            embed_data = _extract_instagram_public_embed(resolved_url)
            if embed_data:
                if not images and embed_data.get("images"):
                    images = embed_data["images"]
                if not has_video and embed_data.get("video_url"):
                    formats.insert(
                        0,
                        FormatOption(
                            format_id="embed_video",
                            label="MP4 Video gốc Instagram (Không watermark)",
                            ext="mp4",
                            media_type="video",
                            has_audio=True,
                            codec="H.264",
                            no_watermark=True,
                        ),
                    )
                    has_video = True
                if not thumbnail and embed_data.get("thumbnail"):
                    thumbnail = embed_data["thumbnail"]
                if not title and embed_data.get("title"):
                    title = embed_data["title"]
                if not author and embed_data.get("author"):
                    author = embed_data["author"]

        # OpenGraph fallback for public photo posts
        if not has_video and not images and platform in ("facebook", "instagram", "threads", "tiktok"):
            og_images, og_title = _extract_public_opengraph(resolved_url)
            if og_images:
                images = og_images
                thumbnail = thumbnail or og_images[0].url
                if not title and og_title:
                    title = og_title

    if not formats and not images:
        raise ValueError(_format_user_error(platform, ydl_error))

    if not title:
        title = f"{platform.capitalize()} Media"
    if len(title) > 140:
        title = title[:137].rstrip() + "..."

    return MediaAnalysis(
        platform=platform,
        url=resolved_url,
        title=title,
        author=author,
        thumbnail=thumbnail,
        duration=duration,
        has_ffmpeg=HAS_FFMPEG,
        formats=formats,
        images=images,
    )


def _download_instagram_embed_video(url: str, tmpdir: Path) -> tuple[Path, str, str]:
    """Download a validated public Instagram embed video stream to tmpdir."""
    resolved = _resolve_share_url(url, "instagram")
    embed_data = _extract_instagram_public_embed(resolved)
    video_url = embed_data.get("video_url") or ""
    if not video_url:
        raise ValueError("Không lấy được luồng video từ trang nhúng công khai của Instagram.")

    validate_cdn_image_url(video_url)
    out_path = tmpdir / "instagram_video.mp4"
    total = 0

    with httpx.Client(follow_redirects=True, timeout=30.0) as client:
        with client.stream("GET", video_url, headers={"User-Agent": BROWSER_USER_AGENT}) as resp:
            if resp.status_code != 200:
                raise ValueError(f"Không thể tải video Instagram (mã lỗi {resp.status_code}).")
            validate_cdn_image_url(str(resp.url))
            with out_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > MAX_DIRECT_VIDEO_BYTES:
                        raise ValueError("Dung lượng video vượt quá giới hạn 200MB.")
                    fh.write(chunk)

    title = embed_data.get("title") or embed_data.get("author") or "instagram_video"
    clean_name = f"{sanitize_filename(title)}.mp4"
    return out_path, clean_name, "video/mp4"


def download_video_or_audio(
    url: str,
    format_id: str | None = None,
    media_type: str = "video",
) -> tuple[Path, str, str, Path]:
    """Download video or audio to a temporary directory.

    Returns (file_path, download_filename, mime_type, temp_dir_to_cleanup).
    """
    safe_fid = validate_format_id(format_id)
    tmpdir = Path(tempfile.mkdtemp(prefix="smd_"))

    try:
        if safe_fid == "embed_video":
            file_path, clean_name, mime_type = _download_instagram_embed_video(url, tmpdir)
            return file_path, clean_name, mime_type, tmpdir

        _, platform = validate_media_url(url)
        resolved_url = _resolve_share_url(url, platform)

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 25,
            "retries": 2,
            "outtmpl": str(tmpdir / "media.%(ext)s"),
        }

        if media_type == "audio" or safe_fid == "audio_best":
            if HAS_FFMPEG:
                ydl_opts["format"] = "bestaudio/best"
                ydl_opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ]
            else:
                ydl_opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
        else:
            if safe_fid and safe_fid != "best_nowm":
                if HAS_FFMPEG:
                    ydl_opts["format"] = f"{safe_fid}+bestaudio[ext=m4a]/{safe_fid}+bestaudio/{safe_fid}"
                    ydl_opts["merge_output_format"] = "mp4"
                else:
                    ydl_opts["format"] = safe_fid
            else:
                if HAS_FFMPEG:
                    ydl_opts["format"] = (
                        "bv*[ext=mp4][format_id!*=watermark][format_note!*=watermark]+ba[ext=m4a]/"
                        "b[ext=mp4][format_id!*=watermark][format_note!*=watermark]/"
                        "bv*[format_id!*=watermark]+ba/"
                        "b[format_id!*=watermark]/best"
                    )
                    ydl_opts["merge_output_format"] = "mp4"
                else:
                    ydl_opts["format"] = (
                        "b[ext=mp4][format_id!*=watermark][format_note!*=watermark]/"
                        "b[format_id!*=watermark]/best[ext=mp4]/best"
                    )

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(resolved_url, download=True)
            if isinstance(info, dict) and info.get("_type") == "playlist" and info.get("entries"):
                entries = [e for e in list(info["entries"])[:1] if isinstance(e, dict)]
                info = entries[0] if entries else info
            title = str((info or {}).get("title") or "media")

        files = [
            p
            for p in tmpdir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not files:
            raise ValueError("Không tạo được tệp tải xuống.")

        output_file = max(files, key=lambda p: p.stat().st_size)
        ext = output_file.suffix.lstrip(".") or ("mp3" if media_type == "audio" else "mp4")
        clean_name = f"{sanitize_filename(title)}.{ext}"
        mime_type = mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
        return output_file, clean_name, mime_type, tmpdir
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


async def fetch_cdn_image(image_url: str) -> tuple[bytes, str, str]:
    """Safely fetch a validated social media CDN image."""
    clean_url = validate_cdn_image_url(image_url)
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }

    async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
        async with client.stream("GET", clean_url, headers=headers) as resp:
            if resp.status_code != 200:
                raise ValueError(f"Không thể tải ảnh (mã lỗi {resp.status_code}).")

            final_url = str(resp.url)
            validate_cdn_image_url(final_url)

            content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            if not content_type.startswith("image/"):
                raise ValueError("Nội dung trả về không phải hình ảnh hợp lệ.")

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise ValueError("Kích thước ảnh vượt quá giới hạn 25MB.")
                chunks.append(chunk)

    ext = mimetypes.guess_extension(content_type) or ".jpg"
    if ext == ".jpe":
        ext = ".jpg"
    return b"".join(chunks), content_type, ext.lstrip(".")


async def build_images_zip(image_urls: list[str], title: str) -> tuple[Path, str, Path]:
    """Download multiple validated CDN images and bundle them into a ZIP archive."""
    if not image_urls:
        raise ValueError("Danh sách ảnh trống.")
    if len(image_urls) > 40:
        raise ValueError("Chỉ hỗ trợ nén tối đa 40 ảnh mỗi lần.")

    tmpdir = Path(tempfile.mkdtemp(prefix="smd_zip_"))
    zip_path = tmpdir / "images.zip"
    clean_title = sanitize_filename(title or "album")

    try:
        count = 0
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for idx, raw_u in enumerate(image_urls, start=1):
                try:
                    data, _, ext = await fetch_cdn_image(raw_u)
                    zf.writestr(f"{clean_title}_{idx:02d}.{ext}", data)
                    count += 1
                except ValueError:
                    continue

        if count == 0:
            raise ValueError("Không tải được ảnh nào để nén ZIP.")

        return zip_path, f"{clean_title}_album.zip", tmpdir
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
