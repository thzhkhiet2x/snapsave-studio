"""Media metadata extraction & download helpers using yt-dlp and gallery-dl."""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yt_dlp

from .security import sanitize_filename, validate_cdn_image_url, validate_format_id

HAS_FFMPEG: bool = bool(shutil.which("ffmpeg"))

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".heic")
MAX_IMAGE_BYTES = 25 * 1024 * 1024  # 25 MB per image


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
    # TikTok extractor labels watermarked download_addr streams explicitly
    if fid.startswith("download_addr"):
        return True
    return False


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


def _extract_video_formats(info: dict[str, Any]) -> list[FormatOption]:
    """Build clean, deduplicated video & audio download options preferring non-watermarked streams."""
    raw_formats = info.get("formats") or []
    if not raw_formats and info.get("url"):
        raw_formats = [info]

    video_candidates = [
        f
        for f in raw_formats
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and f.get("protocol") not in ("mhtml", "storyboard")
    ]

    # Prefer non-watermarked streams if any exist
    non_wm = [f for f in video_candidates if not _is_watermarked(f)]
    pool = non_wm if non_wm else video_candidates

    # If FFmpeg is missing, prefer progressive streams (video + audio together)
    if not HAS_FFMPEG:
        progressive = [f for f in pool if f.get("acodec") not in (None, "none")]
        if progressive:
            pool = progressive

    # Group by resolution height and pick the most compatible best stream per height
    by_height: dict[int, dict[str, Any]] = {}
    for fmt in pool:
        height = int(fmt.get("height") or 0)
        ext = str(fmt.get("ext") or "mp4").lower()
        vcodec = str(fmt.get("vcodec") or "").lower()
        has_audio = fmt.get("acodec") not in (None, "none")
        is_mp4 = ext == "mp4"
        is_h264 = vcodec.startswith("avc") or "h264" in vcodec
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0)

        score = (
            1 if not _is_watermarked(fmt) else 0,
            1 if has_audio else 0,
            1 if is_mp4 else 0,
            1 if is_h264 else 0,
            tbr,
        )

        prev = by_height.get(height)
        if prev is None or score > prev["_score"]:
            by_height[height] = {**fmt, "_score": score}

    options: list[FormatOption] = []
    for height in sorted(by_height.keys(), reverse=True):
        fmt = by_height[height]
        fid = str(fmt.get("format_id") or "")
        if not fid:
            continue
        has_audio = fmt.get("acodec") not in (None, "none")
        if not has_audio and not HAS_FFMPEG:
            continue

        quality_tag = f"{height}p" if height > 0 else "Video gốc"
        if height >= 1080:
            quality_tag += " Full HD"
        elif height >= 720:
            quality_tag += " HD"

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

    # Always add a smart default option at top if we found no discrete height options but video exists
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

    # Add audio extraction option if any audio exists in formats
    has_any_audio = any(f.get("acodec") not in (None, "none") for f in raw_formats)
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


def _should_probe_images(url: str, platform: str, found_videos: bool) -> bool:
    """Decide whether to also query gallery-dl for photo/carousel extraction."""
    lower = url.lower()
    if not found_videos:
        return True
    if platform == "tiktok" and "/photo/" in lower:
        return True
    if platform == "instagram" and "/p/" in lower:
        return True
    if platform == "facebook" and any(k in lower for k in ("/photo", "/posts/", "story_fbid")):
        return True
    return False


def analyze_url(url: str, platform: str) -> MediaAnalysis:
    """Analyze a public social media URL and return preview metadata, video formats, and/or images."""
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 2,
        "http_headers": {"User-Agent": BROWSER_USER_AGENT},
    }

    info: dict[str, Any] | None = None
    ydl_error: str | None = None

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            extracted = ydl.extract_info(url, download=False)
            if isinstance(extracted, dict):
                # If a carousel/playlist entry list is returned, inspect first entry
                if extracted.get("_type") == "playlist" and extracted.get("entries"):
                    entries = [e for e in extracted["entries"] if isinstance(e, dict)]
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

    images: list[ImageItem] = []
    if _should_probe_images(url, platform, found_videos=bool(formats)):
        g_images, g_title, g_author = _extract_images_with_gallery_dl(url)
        images = g_images
        if not title and g_title:
            title = g_title
        if not author and g_author:
            author = g_author
        if not thumbnail and images:
            thumbnail = images[0].url

    if not formats and not images:
        hint = (
            "Không thể lấy nội dung từ đường dẫn này. "
            "Hãy kiểm tra lại bài viết có đang ở chế độ công khai (Public) hay không."
        )
        if ydl_error and "login" in ydl_error.lower():
            hint = (
                "Bài viết này yêu cầu đăng nhập hoặc ở chế độ riêng tư. "
                "Công cụ chỉ hỗ trợ nội dung công khai."
            )
        raise ValueError(hint)

    if not title:
        title = f"{platform.capitalize()} Media"
    if len(title) > 140:
        title = title[:137].rstrip() + "..."

    return MediaAnalysis(
        platform=platform,
        url=url,
        title=title,
        author=author,
        thumbnail=thumbnail,
        duration=duration,
        has_ffmpeg=HAS_FFMPEG,
        formats=formats,
        images=images,
    )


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

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 2,
        "outtmpl": str(tmpdir / "media.%(ext)s"),
        "http_headers": {"User-Agent": BROWSER_USER_AGENT},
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

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = str((info or {}).get("title") or "media")

        files = [
            p
            for p in tmpdir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not files:
            raise ValueError("Không tạo được tệp tải xuống.")

        # Choose largest output file (the merged/final output)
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

            # Re-validate final redirect host to prevent open-redirect SSRF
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
