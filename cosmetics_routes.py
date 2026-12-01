"""FastAPI APIRouter — косметика-рамки v3.19.0 (изолированный модуль).

Идея §8: рамки выделены из honey_routes в отдельный модуль, падение
которого не роняет остальной бот. Роуты:

  GET  /api/cosmetics/frames                — каталог (legacy + загруженные)
  POST /api/cosmetics/frames/upload         — загрузка рамки (только Матка)
  GET  /api/cosmetics/frames/delete_stats   — предпросмотр удаления (Матка)
  POST /api/cosmetics/frames/delete         — жёсткое удаление с возвратом мёда (Матка)
  GET  /frames/{filename}                  — раздача файлов-оверлеев (как /avatars)

Покупка/надевание остаются в honey_routes (user-level, unchanged);
экран магазина (profile.html #sec-frames) берёт каталог из web.py.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Form, UploadFile
from fastapi.responses import FileResponse, Response

import cosmetics
import db
from deps import (JSONResponse, get_current_guild_id, require_user,
                  require_superuser)

_log = logging.getLogger("cosmetics_routes")

router = APIRouter()

_FRAME_FILE_RE = re.compile(r"^\d+_[a-z][a-z0-9_]{0,31}\.(png|webp|apng|svg)$")


@router.get("/api/cosmetics/frames")
async def api_frames_catalog(_user: dict = Depends(require_user)):
    """Каталог рамок гильдии: legacy CSS + загруженные файлы-оверлеи."""
    guild_id = get_current_guild_id(_user)
    return JSONResponse({"ok": True,
                         "frames": await cosmetics.catalog_list(int(guild_id))})


@router.post("/api/cosmetics/frames/upload")
async def api_frame_upload(
    file: UploadFile,
    _user: dict = Depends(require_superuser),
    key: str = Form(...),
    name: str = Form(...),
    cost: int = Form(100),
    glow_color: str = Form(""),
    glow_strength: int = Form(0),
    hue_shift: int = Form(0),
    pulse: bool = Form(False),
):
    """Загрузка рамки-оверлея (только Матка).

    Атомарно: валидация файла → диск → каталог. Ошибки отображаются в
    админке как есть (file_too_large / not_square / svg_forbidden_tag /
    duplicate_key / bad_key / ...).
    """
    guild_id = get_current_guild_id(_user)
    data = await file.read()
    error, _mime, ext = cosmetics.validate_upload(file.filename or "", data)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    kind = "animated" if ext in ("apng", "webp") else "static"
    if ext == "webp" and _mime != "image/webp":
        # sniff продетектил webp-статику: WebP может быть и статикой —
        # анимация детектится не всегда, безопасно считаем animated
        kind = "animated"
    effects = {"glow_color": glow_color, "glow_strength": glow_strength,
               "hue_shift": hue_shift, "pulse": pulse}
    result = await cosmetics.frame_add(
        int(guild_id), key, name, kind, ext, cost, effects,
        created_by=_user.get("discord_id"), file_bytes=data)
    if not result.get("ok"):
        code = 409 if result.get("error") == "duplicate_key" else 400
        return JSONResponse(result, status_code=code)
    return JSONResponse({"ok": True, "key": key, "kind": kind, "ext": ext})


@router.get("/api/cosmetics/frames/delete_stats")
async def api_frame_delete_stats(key: str, _user: dict = Depends(require_superuser)):
    """Предпросмотр удаления для подтверждения: {affected, refund}."""
    guild_id = get_current_guild_id(_user)
    stats = await cosmetics.delete_stats(int(guild_id), key)
    if stats is None:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    return JSONResponse({"ok": True, **stats})


@router.post("/api/cosmetics/frames/delete")
async def api_frame_delete(key: str = Form(...),
                           _user: dict = Depends(require_superuser)):
    """Жёсткое удаление: снять у всех, удалить владение, вернуть мёд, файл."""
    guild_id = get_current_guild_id(_user)
    result = await cosmetics.frame_delete(int(guild_id), key)
    if not result.get("ok"):
        code = 404 if result.get("error") == "not_found" else 400
        return JSONResponse(result, status_code=code)
    return JSONResponse(result)


# ---------- раздача файлов-оверлеев (паттерн /avatars, web.py:143) ----------

@router.get("/frames/{filename}")
async def serve_frame_file(filename: str):
    """Раздача файла рамки: /frames/{guild}_{key}.{ext}.

    Валидация имени по whitelist-regex (без .. и слэшей), FileResponse
    с кешем; 404 Response при отсутствии файла.
    """
    if not _FRAME_FILE_RE.fullmatch(filename):
        return Response(status_code=404)
    path: Path = cosmetics.frames_dir() / filename
    if not path.is_file():
        return Response(status_code=404)
    media = {
        ".png": "image/png", ".apng": "image/apng",
        ".webp": "image/webp", ".svg": "image/svg+xml",
    }.get(path.suffix, "application/octet-stream")
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "public, max-age=86400"})
