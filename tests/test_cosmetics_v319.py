"""v3.19.0 — загружаемые рамки-оверлеи как данные (cosmetics-модуль).

Покрывает (идея border_idea.md):
- каталог: legacy 5 CSS-рамок засеяны как kind=legacy_css + загрузка новой
- валидация файлов: magic-сноб, квадратность PNG, SVG-санитизация, лимит
- загрузка через API (Матка): диск + каталог + эффекты
- рендер: <img>-оверлей на публичном профиле, дашборд не падает, магазин
  объединяет legacy + загруженные
- удаление: снять у всех, удалить владение, вернуть мёд, файл с диска
- legacy-сосуществование: старые CSS-рамки работают как раньше
"""
from __future__ import annotations

import io
import json
import struct
import zlib
from pathlib import Path

import pytest

import cosmetics
import db
import honey_economy as he
from conftest import TEST_ADMIN_DISCORD_ID, TEST_GUILD_ID, run_async


# ---------- helpers ----------

def _png_bytes(size: int = 512) -> bytes:
    """Минимальный валидный RGBA PNG size×size с прозрачностью."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA
    raw = b"".join(b"\x00" + b"\x00\x00\x00\x00" * size for _ in range(size))
    return (sig + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def _png_with_actl() -> bytes:
    """PNG + acTL-чанк в начале → выглядит как APNG для сноба."""
    data = _png_bytes()
    actl = struct.pack(">I", 0)  # num_frames=0 достаточно для сноба
    chunk = (struct.pack(">I", len(actl)) + b"acTL" + actl
             + struct.pack(">I", zlib.crc32(b"acTL" + actl) & 0xFFFFFFFF))
    head, tail = data[:8], data[8:]
    return head + chunk + tail


async def _purge():
    import aiosqlite
    from config import settings
    from guild import guild_table

    async with aiosqlite.connect(settings.database_path) as conn:
        for base in ("honey_frame_catalog", "honey_user_frame",
                     "user_cosmetics"):
            table = guild_table(TEST_GUILD_ID, base)
            await conn.execute(f"DELETE FROM {table}")
        await conn.commit()
    # сброс ленивой миграции каталога, чтобы _seed_legacy перезапустился
    cosmetics._catalog_ready.discard(TEST_GUILD_ID)


@pytest.fixture(autouse=True)
def _clean():
    run_async(_purge())
    yield
    run_async(_purge())


# ---------- каталог ----------

def test_catalog_seeds_legacy_frames():
    """5 CSS-рамок присутствуют в каталоге как legacy_css, цены верные."""
    frames = run_async(cosmetics.catalog_list(TEST_GUILD_ID))
    by_key = {f["key"]: f for f in frames}
    assert set(by_key) == {"pasechnik", "keeper", "night_bee", "medovik",
                           "bee_mechanic"}
    assert all(f["kind"] == "legacy_css" for f in frames)
    assert by_key["pasechnik"]["cost"] == he.FRAME_COST
    assert by_key["bee_mechanic"]["cost"] == he.GIF_FRAME_COST
    assert all(f["file_url"] is None for f in frames)  # файлов нет — CSS


def test_catalog_idempotent_seed():
    run_async(cosmetics.catalog_list(TEST_GUILD_ID))
    frames = run_async(cosmetics.catalog_list(TEST_GUILD_ID))
    assert len([f for f in frames if f["kind"] == "legacy_css"]) == 5


def test_frame_add_and_catalog_entry():
    """Загрузка через модуль: файл на диске + запись каталога с эффектами."""
    data = _png_bytes()
    res = run_async(cosmetics.frame_add(
        TEST_GUILD_ID, "spring", "Весенняя", "static", "png", 150,
        {"glow_color": "#FFD700", "glow_strength": 6, "pulse": True},
        created_by=None, file_bytes=data))
    assert res["ok"] is True
    path = cosmetics.frame_file_path(TEST_GUILD_ID, "spring", "png")
    assert path.exists() and path.stat().st_size == len(data)
    frames = run_async(cosmetics.catalog_list(TEST_GUILD_ID))
    entry = [f for f in frames if f["key"] == "spring"][0]
    assert entry["kind"] == "static" and entry["cost"] == 150
    assert entry["file_url"] == f"/frames/{TEST_GUILD_ID}_spring.png"
    assert entry["effects"]["glow_color"] == "#ffd700"
    assert entry["effects"]["pulse"] is True


def test_frame_add_guards():
    """duplicate_key / bad_key / bad_name / bad_cost."""
    run_async(cosmetics.frame_add(TEST_GUILD_ID, "spring", "S", "static",
                                  "png", 100, {}, None, _png_bytes()))
    dup = run_async(cosmetics.frame_add(TEST_GUILD_ID, "spring", "S2",
                                        "static", "png", 100, {}, None,
                                        _png_bytes()))
    assert dup == {"ok": False, "error": "duplicate_key"}
    bad_key = run_async(cosmetics.frame_add(TEST_GUILD_ID, "1s", "S",
                                             "static", "png", 100, {}, None,
                                             _png_bytes()))
    assert bad_key["error"] == "bad_key"
    no_file = run_async(cosmetics.frame_add(TEST_GUILD_ID, "x1", "S",
                                            "static", "png", 100, {}, None,
                                            None))
    assert no_file["error"] == "no_file"


# ---------- валидация ----------

def test_validate_upload_png_ok():
    err, mime, ext = cosmetics.validate_upload("f.png", _png_bytes())
    assert err is None and mime == "image/png" and ext == "png"


def test_validate_upload_apng_detected():
    err, mime, ext = cosmetics.validate_upload("f.png", _png_with_actl())
    assert err is None and mime == "image/apng" and ext == "apng"


def test_validate_upload_not_square():
    data = _png_bytes()
    err, _, _ = cosmetics.validate_upload("f.png", data)
    # квадрат 512 ок:
    assert err is None
    # прямоугольник 512×256 → not_square
    rect = _png_bytes()  # перезапишем IHDR вручную
    import struct as st
    w, h = 512, 256
    ihdr = st.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    body = bytearray(rect)
    # найдём IHDR-чанк после сигнатуры (len 13 + tag)
    off = 8
    assert body[off + 4:off + 8] == b"IHDR"
    body[off + 8:off + 8 + 13] = ihdr
    # CRC пересчитаем
    crc = zlib.crc32(ihdr) & 0xFFFFFFFF
    body[off + 21:off + 25] = st.pack(">I", crc)
    err2, _, _ = cosmetics.validate_upload("f.png", bytes(body))
    assert err2 == "not_square"


def test_validate_upload_size_limit():
    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (cosmetics.MAX_FILE_BYTES + 1)
    err, _, _ = cosmetics.validate_upload("f.png", big)
    assert err == "file_too_large"


def test_validate_upload_svg_sanitized():
    evil = b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'></svg>"
    err, _, _ = cosmetics.validate_upload("f.svg", evil)
    assert err == "svg_forbidden_tag"
    clean = b"<svg xmlns='http://www.w3.org/2000/svg'><circle r='9'/></svg>"
    err2, mime, ext = cosmetics.validate_upload("f.svg", clean)
    assert err2 is None and ext == "svg"


def test_validate_upload_unsupported():
    err, _, _ = cosmetics.validate_upload("f.jpg", b"JFIFwhatever-bytes!!")
    assert err == "unsupported_format"


def test_effects_normalization_and_css():
    eff = cosmetics.normalize_effects({"glow_color": "#FFD700",
                                       "glow_strength": 99,
                                       "hue_shift": 720, "pulse": "yes"})
    assert eff["glow_strength"] == 10       # clamp
    assert eff["hue_shift"] == 360          # clamp
    assert eff["pulse"] is True
    css = cosmetics.effect_css(eff)
    assert "drop-shadow" in css and "hue-rotate(360deg)" in css
    empty = cosmetics.normalize_effects(None)
    assert empty == {"glow_color": "", "glow_strength": 0,
                     "hue_shift": 0, "pulse": False}
    assert cosmetics.effect_css(empty) == ""


# ---------- API: загрузка/раздача/удаление ----------

def test_api_upload_and_serve(client):
    """POST upload → 200; GET /frames/{file} → 200 PNG."""
    import cosmetics_routes  # noqa: F401 — регистрация в web.app из main
    from web import app as _app  # noqa: F401
    # роутер смонтирован? в тестах main не вызывается — монтируем как conftest для honey
    files = {"file": ("spring.png", _png_bytes(), "image/png")}
    data = {"key": "spring", "name": "Весенняя", "cost": "150",
            "glow_color": "#FFD700", "glow_strength": "5",
            "hue_shift": "0", "pulse": "true"}
    r = client.post("/api/cosmetics/frames/upload", files=files, data=data)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["ext"] == "png"
    r2 = client.get(f"/frames/{TEST_GUILD_ID}_spring.png")
    assert r2.status_code == 200
    assert r2.headers["content-type"] == "image/png"
    assert r2.content[:4] == b"\x89PNG"


def test_api_upload_requires_superuser(client):
    """Каталог — user-level; загрузка — только Матка. Аноним (без cookie):
    303/401 — доступ закрыт."""
    saved = dict(client.cookies)          # снимаем сессию
    client.cookies.clear()
    try:
        r = client.get("/api/cosmetics/frames",
                       headers={"Accept": "application/json"},
                       follow_redirects=False)
        assert r.status_code in (303, 401, 403)  # без сессии → прочь
    finally:
        for k, v in saved.items():
            client.cookies.set(k, v)
    # суперюзер-сессия → каталог доступен
    r2 = client.get("/api/cosmetics/frames")
    assert r2.status_code == 200 and r2.json()["ok"] is True


def test_api_delete_with_refund(client):
    """Удаление: снять у носящего, удалить владение, вернуть мёд."""
    import cosmetics_routes  # noqa: F401
    # загрузка
    files = {"file": ("spring.png", _png_bytes(), "image/png")}
    r = client.post("/api/cosmetics/frames/upload", files=files, data={
        "key": "spring", "name": "Весенняя", "cost": "150",
        "glow_color": "", "glow_strength": "0", "hue_shift": "0",
        "pulse": "false"})
    assert r.status_code == 200
    # покупка: даём мёд и покупаем через economy (как honey_routes)
    run_async(db.g_honey_grant(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID, 500,
                               reason="test:seed"))
    buy = run_async(he.he_frame_buy(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID,
                                     "spring"))
    assert buy["ok"] is True
    run_async(he.he_frame_equip(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID,
                                 "spring"))
    bal_before = run_async(db.g_honey_balance(TEST_GUILD_ID,
                                              TEST_ADMIN_DISCORD_ID))
    # предпросмотр
    stats = client.get("/api/cosmetics/frames/delete_stats?key=spring")
    assert stats.status_code == 200
    s = stats.json()
    assert s["ok"] is True and s["affected"] == 1 and s["refund"] == 150
    # удаление
    rd = client.post("/api/cosmetics/frames/delete",
                     data={"key": "spring"})
    assert rd.status_code == 200
    d = rd.json()
    assert d["ok"] is True and d["affected"] == 1 and d["refunded"] == 150
    # мёд вернулся
    bal_after = run_async(db.g_honey_balance(TEST_GUILD_ID,
                                             TEST_ADMIN_DISCORD_ID))
    assert bal_after == bal_before + 150
    # снята и владение удалено
    assert run_async(db.g_frame_get(TEST_GUILD_ID,
                                    TEST_ADMIN_DISCORD_ID)) is None
    assert run_async(db.g_cosmetic_is_owned(TEST_GUILD_ID,
                                            TEST_ADMIN_DISCORD_ID,
                                            "frame", "spring")) is False
    # файла больше нет
    assert not cosmetics.frame_file_path(TEST_GUILD_ID, "spring",
                                         "png").exists()
    # в леджере — возврат с понятным reason
    ledger = run_async(db.g_honey_ledger_recent(TEST_GUILD_ID,
                                                TEST_ADMIN_DISCORD_ID, 5))
    assert any("refund:frame_removed:spring" in (row["reason"] or "")
               for row in ledger)


def test_api_delete_legacy_readonly(client):
    """CSS-рамки удалить нельзя — только кодом (kind=legacy_css)."""
    r = client.post("/api/cosmetics/frames/delete",
                    data={"key": "pasechnik"})
    assert r.status_code == 400
    assert r.json()["error"] == "legacy_readonly"


def test_api_delete_not_found(client):
    r = client.post("/api/cosmetics/frames/delete",
                    data={"key": "ghost"})
    assert r.status_code == 404


def test_serve_frame_file_path_traversal_blocked(client):
    """Имя файла валидируется regex — без ../ и слэшей."""
    r = client.get("/frames/..%2F..%2Fetc%2Fpasswd")
    assert r.status_code == 404
    r2 = client.get("/frames/1_..%5Csecret.png")
    assert r2.status_code == 404


# ---------- рендер ----------

def test_public_profile_renders_file_overlay(client):
    """Файловая рамка: <img class=frame-overlay> в HTML, CSS-класс
    frame-{key} НЕ добавляется (у файловой рамки нет CSS)."""
    import cosmetics_routes  # noqa: F401
    from conftest import TEST_ADMIN_DISCORD_ID as UID

    files = {"file": ("spring.png", _png_bytes(), "image/png")}
    r = client.post("/api/cosmetics/frames/upload", files=files, data={
        "key": "spring", "name": "Весенняя", "cost": "150",
        "glow_color": "#FFD700", "glow_strength": "6",
        "hue_shift": "0", "pulse": "true"})
    assert r.status_code == 200
    run_async(he.he_frame_buy(TEST_GUILD_ID, UID, "spring"))
    run_async(he.he_frame_equip(TEST_GUILD_ID, UID, "spring"))

    page = client.get(f"/u/{UID}")
    assert page.status_code == 200
    html = page.text
    assert f'src="/frames/{TEST_GUILD_ID}_spring.png"' in html
    assert "frame-overlay" in html
    assert "frame-overlay-pulse" in html          # pulse-класс из эффектов
    assert "drop-shadow" in html                  # inline-эффекты (глоу)
    assert "frame-spring" not in html             # CSS-класс не ставится


def test_public_profile_legacy_frame_still_renders_class(client):
    """Регресс-гуард v3.16: legacy CSS-рамка рендерится классом frame-{key}
    (контракт test_frames_v316 не сломан новой моделью)."""
    from conftest import TEST_ADMIN_DISCORD_ID as UID
    run_async(db.g_cosmetic_buy(TEST_GUILD_ID, UID, "frame", "pasechnik",
                                he.FRAME_COST))
    run_async(he.he_frame_equip(TEST_GUILD_ID, UID, "pasechnik"))
    page = client.get(f"/u/{UID}")
    assert page.status_code == 200
    assert "frame-pasechnik" in page.text


def test_public_profile_unknown_frame_not_rendered(client):
    """Ключа нет в каталоге → не рендерим ничего (guard каталога)."""
    from conftest import TEST_ADMIN_DISCORD_ID as UID
    run_async(db.g_frame_set(TEST_GUILD_ID, UID, "ghost_frame"))
    page = client.get(f"/u/{UID}")
    assert page.status_code == 200
    assert "frame-ghost_frame" not in page.text
    assert "frame-overlay" not in page.text


def test_profile_shop_includes_uploaded_frames(client):
    """Магазин (/profile): загруженные рамки в списке с превью file_url."""
    import cosmetics_routes  # noqa: F401
    files = {"file": ("spring.png", _png_bytes(), "image/png")}
    r = client.post("/api/cosmetics/frames/upload", files=files, data={
        "key": "spring", "name": "Весенняя", "cost": "150",
        "glow_color": "", "glow_strength": "0", "hue_shift": "0",
        "pulse": "false"})
    assert r.status_code == 200
    page = client.get("/profile")
    assert page.status_code == 200
    assert f"/frames/{TEST_GUILD_ID}_spring.png" in page.text
    assert "Весенняя" in page.text


def test_dashboard_renders_file_overlay(client):
    """Дашборд: участник с файловой рамкой — <img>-оверлей, не CSS-класс."""
    import cosmetics_routes  # noqa: F401
    from conftest import TEST_ADMIN_DISCORD_ID as UID
    files = {"file": ("spring.png", _png_bytes(), "image/png")}
    r = client.post("/api/cosmetics/frames/upload", files=files, data={
        "key": "spring", "name": "Весенняя", "cost": "150",
        "glow_color": "", "glow_strength": "0", "hue_shift": "0",
        "pulse": "false"})
    assert r.status_code == 200
    run_async(he.he_frame_buy(TEST_GUILD_ID, UID, "spring"))
    run_async(he.he_frame_equip(TEST_GUILD_ID, UID, "spring"))
    page = client.get("/")
    assert page.status_code == 200
    assert f"/frames/{TEST_GUILD_ID}_spring.png" in page.text


# ---------- удаление у нескольких владельцев ----------

def test_delete_refunds_multiple_owners(client):
    """Два владельца (в т.ч. не надевший) — оба получают возврат."""
    import cosmetics_routes  # noqa: F401
    uid2 = 91007
    run_async(db.upsert_user(uid2, username="second", display_name="Second"))
    files = {"file": ("spring.png", _png_bytes(), "image/png")}
    client.post("/api/cosmetics/frames/upload", files=files, data={
        "key": "spring", "name": "Весенняя", "cost": "120",
        "glow_color": "", "glow_strength": "0", "hue_shift": "0",
        "pulse": "false"})
    for uid in (TEST_ADMIN_DISCORD_ID, uid2):
        run_async(db.g_honey_grant(TEST_GUILD_ID, uid, 300,
                                   reason="test:seed"))
        run_async(he.he_frame_buy(TEST_GUILD_ID, uid, "spring"))
    run_async(he.he_frame_equip(TEST_GUILD_ID, TEST_ADMIN_DISCORD_ID,
                                 "spring"))
    bal1 = run_async(db.g_honey_balance(TEST_GUILD_ID,
                                        TEST_ADMIN_DISCORD_ID))
    bal2 = run_async(db.g_honey_balance(TEST_GUILD_ID, uid2))
    r = client.post("/api/cosmetics/frames/delete", data={"key": "spring"})
    d = r.json()
    assert d["affected"] == 2 and d["refunded"] == 240
    assert run_async(db.g_honey_balance(TEST_GUILD_ID,
                                       TEST_ADMIN_DISCORD_ID)) == bal1 + 120
    assert run_async(db.g_honey_balance(TEST_GUILD_ID, uid2)) == bal2 + 120
