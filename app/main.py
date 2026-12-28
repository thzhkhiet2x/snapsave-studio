"""FastAPI application for the Social Media Downloader web app."""

from __future__ import annotations

import asyncio
import logging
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


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
