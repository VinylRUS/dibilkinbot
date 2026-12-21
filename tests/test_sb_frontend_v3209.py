"""v3.20.9 fix: синтаксис всех JS «Морского боя» должен парситься.

Регрессия бага «полей не видно»: в static/js/sb_board.js был незакрытый
for → node SyntaxError → window.SB не определялся → сетки не рисовались,
экран выглядел пустым. Тест прогоняет через `node --check`:
- static/js/sb_board.js (общий рендер досок);
- inline-<script> обоих шаблонов (games_sb.html / games_sb_room.html),
  с заменой Jinja-выражений {{...}}/{%...%} на безопасные заглушки.
Если node недоступен — тест мягко пропускается (skip).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

SB_JS = REPO / "static" / "js" / "sb_board.js"
TEMPLATES = [REPO / "templates" / "games_sb.html",
             REPO / "templates" / "games_sb_room.html"]


def _node_check(source: str) -> str | None:
    """None = ок, иначе текст ошибки node."""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(source)
        path = f.name
    try:
        r = subprocess.run([NODE, "--check", path], capture_output=True, text=True,
                           timeout=30)
        return None if r.returncode == 0 else r.stderr
    finally:
        Path(path).unlink(missing_ok=True)


@pytest.mark.skipif(NODE is None, reason="node недоступен — JS-чек пропущен")
def test_sb_board_js_parses():
    err = _node_check(SB_JS.read_text(encoding="utf-8"))
    assert err is None, f"sb_board.js не парсится (экран останется без досок):\n{err}"


@pytest.mark.skipif(NODE is None, reason="node недоступен — JS-чек пропущен")
@pytest.mark.parametrize("tpl", TEMPLATES, ids=lambda p: p.name)
def test_sb_template_inline_js_parses(tpl: Path):
    src = tpl.read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", src, re.S)
    assert scripts, f"в {tpl.name} нет inline-скриптов — шаблон сломан?"
    for i, body in enumerate(scripts):
        # Jinja-выражения не валидны в JS — подставляем безопасные заглушки
        body = re.sub(r"\{\{.*?\}\}", "null", body, flags=re.S)
        body = re.sub(r"\{%.*?%\}", "", body, flags=re.S)
        err = _node_check(body)
        assert err is None, f"{tpl.name} inline-скрипт #{i} не парсится:\n{err}"
