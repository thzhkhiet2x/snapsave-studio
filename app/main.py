"""FastAPI application for the Social Media Downloader web app."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path
from typing import Literal
from urllib.parse import quote

logging.basicConfig(level=logging.INFO)

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from .extractor import (
    HAS_FFMPEG,
    analyze_url,
    build_images_zip,
    download_video_or_audio,
    fetch_cdn_image,
    has_rapidapi_config,
)
from .security import (
    RateLimiter,
    build_content_disposition,
    sanitize_filename,
    validate_media_url,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="SnapSave Studio — Tải Ảnh & Video Mạng Xã Hội",
    version="1.0.0",
)

analyze_limiter = RateLimiter(max_requests=30, window_seconds=60)
download_limiter = RateLimiter(max_requests=15, window_seconds=60)


class AnalyzeRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)
    format_id: str | None = Field(default="best_nowm", max_length=64)
    media_type: Literal["video", "audio"] = "video"


class ZipImagesRequest(BaseModel):
    urls: list[str] = Field(..., min_length=1, max_length=40)
    title: str = Field(default="album", max_length=120)


class ShortcutRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=4096)


URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")


def _extract_first_url(raw_text: str) -> str:
    """Extract the first HTTP(S) URL from text (handles iOS Share Sheet caption + link)."""
    m = URL_IN_TEXT_RE.search(raw_text or "")
    return m.group(0).rstrip(".,;!?)") if m else (raw_text or "").strip()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "local"


def _enforce_rate_limit(request: Request, limiter: RateLimiter) -> None:
    allowed, retry_after = limiter.check(_client_ip(request))
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Bạn thao tác quá nhanh. Vui lòng thử lại sau {retry_after} giây.",
            headers={"Retry-After": str(retry_after)},
        )


@app.get("/api/health")
async def health_check() -> dict[str, object]:
    return {
        "status": "ok",
        "has_ffmpeg": HAS_FFMPEG,
        "has_rapidapi": has_rapidapi_config(),
    }


@app.post("/api/analyze")
async def api_analyze(payload: AnalyzeRequest, request: Request) -> JSONResponse:
    _enforce_rate_limit(request, analyze_limiter)
    try:
        clean_url, platform = validate_media_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        result = await asyncio.to_thread(analyze_url, clean_url, platform)
        return JSONResponse(content=result.to_dict())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Đã xảy ra lỗi khi phân tích liên kết: {exc}",
        ) from exc


@app.post("/api/download")
async def api_download(payload: DownloadRequest, request: Request) -> FileResponse:
    _enforce_rate_limit(request, download_limiter)
    try:
        clean_url, _ = validate_media_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        file_path, download_name, mime_type, tmpdir = await asyncio.to_thread(
            download_video_or_audio,
            clean_url,
            payload.format_id,
            payload.media_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Không thể tải tệp này: {exc}",
        ) from exc

    headers = {
        "Content-Disposition": build_content_disposition(download_name),
        "X-Download-Filename": quote(download_name, safe=""),
    }
    return FileResponse(
        path=file_path,
        media_type=mime_type,
        headers=headers,
        background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
    )


@app.get("/api/proxy-image")
async def api_proxy_image(
    url: str = Query(..., min_length=10, max_length=4096),
    download: bool = Query(default=False),
    name: str = Query(default="photo", max_length=100),
) -> Response:
    try:
        data, content_type, ext = await fetch_cdn_image(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Không tải được ảnh: {exc}") from exc

    headers: dict[str, str] = {"Cache-Control": "public, max-age=1800"}
    if download:
        filename = f"{sanitize_filename(name)}.{ext}"
        headers["Content-Disposition"] = build_content_disposition(filename)

    return Response(content=data, media_type=content_type, headers=headers)


@app.post("/api/download-zip")
async def api_download_zip(payload: ZipImagesRequest, request: Request) -> FileResponse:
    _enforce_rate_limit(request, download_limiter)
    try:
        zip_path, zip_name, tmpdir = await build_images_zip(payload.urls, payload.title)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Không thể tạo tệp ZIP: {exc}") from exc

    headers = {
        "Content-Disposition": build_content_disposition(zip_name),
        "X-Download-Filename": quote(zip_name, safe=""),
    }
    return FileResponse(
        path=zip_path,
        media_type="application/zip",
        headers=headers,
        background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
    )


async def _handle_shortcut_download(raw_input: str, request: Request) -> Response:
    """One-step endpoint designed for Apple Shortcuts (iOS Share Sheet -> Save to Photos)."""
    _enforce_rate_limit(request, download_limiter)
    extracted = _extract_first_url(raw_input)
    try:
        clean_url, platform = validate_media_url(extracted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        analysis = await asyncio.to_thread(analyze_url, clean_url, platform)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi phân tích liên kết: {exc}") from exc

    # 1. Prefer H.264 MP4 video for maximum iPhone Photos compatibility
    video_formats = [f for f in analysis.formats if f.media_type == "video"]
    if video_formats:
        h264_videos = [f for f in video_formats if f.codec == "H.264"]
        chosen = h264_videos[0] if h264_videos else video_formats[0]
        try:
            file_path, download_name, mime_type, tmpdir = await asyncio.to_thread(
                download_video_or_audio,
                analysis.url,
                chosen.format_id,
                "video",
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Không thể tải video: {exc}") from exc

        return FileResponse(
            path=file_path,
            media_type=mime_type,
            headers={
                "Content-Disposition": build_content_disposition(download_name),
                "X-Download-Filename": quote(download_name, safe=""),
            },
            background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
        )

    # 2. Single photo -> return raw image directly for Save to Photos
    if len(analysis.images) == 1:
        try:
            data, content_type, ext = await fetch_cdn_image(analysis.images[0].url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        filename = f"{sanitize_filename(analysis.title)}.{ext}"
        return Response(
            content=data,
            media_type=content_type,
            headers={
                "Content-Disposition": build_content_disposition(filename),
                "X-Download-Filename": quote(filename, safe=""),
            },
        )

    # 3. Multi-photo album -> return ZIP archive (Apple Shortcuts can Extract Archive -> Save to Photos)
    if len(analysis.images) > 1:
        try:
            zip_path, zip_name, tmpdir = await build_images_zip(
                [img.url for img in analysis.images],
                analysis.title,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return FileResponse(
            path=zip_path,
            media_type="application/zip",
            headers={
                "Content-Disposition": build_content_disposition(zip_name),
                "X-Download-Filename": quote(zip_name, safe=""),
            },
            background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
        )

    # 4. Audio-only fallback
    audio_formats = [f for f in analysis.formats if f.media_type == "audio"]
    if audio_formats:
        file_path, download_name, mime_type, tmpdir = await asyncio.to_thread(
            download_video_or_audio,
            analysis.url,
            audio_formats[0].format_id,
            "audio",
        )
        return FileResponse(
            path=file_path,
            media_type=mime_type,
            headers={
                "Content-Disposition": build_content_disposition(download_name),
                "X-Download-Filename": quote(download_name, safe=""),
            },
            background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
        )

    raise HTTPException(status_code=422, detail="Không tìm thấy ảnh hoặc video để tải.")


@app.post("/api/shortcut")
async def api_shortcut_post(payload: ShortcutRequest, request: Request) -> Response:
    return await _handle_shortcut_download(payload.url, request)


@app.get("/api/shortcut")
async def api_shortcut_get(
    request: Request,
    url: str = Query(..., min_length=8, max_length=4096),
) -> Response:
    return await _handle_shortcut_download(url, request)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
