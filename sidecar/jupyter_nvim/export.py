"""Ноутбук с выводами из `.jupyter-out` → HTML/PDF через nbconvert, без перепрогона.

Выводы плагина живут в `.jupyter-out`, а не в `.ipynb` (§7), поэтому `nbconvert` над самим
файлом дал бы отчёт без единого графика. Здесь собирается временный `.ipynb`: код и markdown —
из файла, выводы — последний прогон каждой ячейки по её `jncell`. Его и получает nbconvert,
без `--execute`: запросы к Redshift второй раз не идут.

Что прогнать перед сборкой (устаревшие и ни разу не запускавшиеся ячейки), решает `jn export`:
ему нужен nvim. Этот модуль только читает диск.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import peek
from .outdir import RUNTIME_FILE, OutDir

_TABLE_HTML = """
import sys, polars as pl
print(pl.read_parquet(sys.argv[1])._repr_html_())
"""


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _table_html(out: OutDir, path: Path) -> str | None:
    """Запасной путь для прогонов до `reprs`: HTML таблицы рисует polars, как в Jupyter."""
    python = peek.polars_python(out)
    if python is None or not path.exists():
        return None
    proc = subprocess.run([python, "-I", "-c", _TABLE_HTML, str(path)],
                          capture_output=True, text=True, timeout=120)
    return proc.stdout if proc.returncode == 0 else None


def outputs(out: OutDir, rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Выводы прогона в nbformat: текст, картинки, html, затем HTML-представления результатов."""
    result: list[dict[str, Any]] = []
    reprs = [out.base / r for r in rec.get("reprs") or []]
    for item in peek.outputs_of(rec):
        kind, rel = item.get("kind"), item.get("path")
        if not rel:
            continue
        path = out.base / rel
        if not path.exists():
            continue
        if kind == "text":
            text = path.read_text(encoding="utf-8")
            span = rec.get("result_span")
            if span and reprs:
                # repr результата заменяется его HTML ниже; вместе с ним — разделитель частей
                start, end = span
                text = text[: start - 1] + text[end:] if start else text[end + 1:]
                text = text.strip("\n") + "\n" if text.strip("\n") else ""
            if text:
                result.append({"output_type": "stream", "name": "stdout", "text": _lines(text)})
        elif kind == "image":
            if path.suffix == ".svg":
                data = {"image/svg+xml": path.read_text(encoding="utf-8")}
            else:
                data = {"image/png": base64.b64encode(path.read_bytes()).decode("ascii")}
            result.append({"output_type": "display_data", "data": data, "metadata": {}})
        elif kind == "html":
            html = path.read_text(encoding="utf-8")
            result.append({"output_type": "display_data", "data": {"text/html": _lines(html)}, "metadata": {}})
        elif kind == "table" and not reprs:
            html = _table_html(out, path)
            if html:
                result.append({"output_type": "display_data", "data": {"text/html": _lines(html)}, "metadata": {}})
    for path in reprs:
        if path.exists():
            html = path.read_text(encoding="utf-8")
            result.append({"output_type": "display_data", "data": {"text/html": _lines(html)}, "metadata": {}})
    return result


def build(notebook: Path) -> tuple[dict[str, Any], list[str]]:
    """`.ipynb` с выводами из `.jupyter-out`. Второе — ячейки кода без выводов на диске."""
    nb = json.loads(notebook.read_text(encoding="utf-8"))
    out = OutDir(notebook)
    empty: list[str] = []
    for i, cell in enumerate(nb.get("cells") or []):
        if cell.get("cell_type") != "code":
            continue
        cid = (cell.get("metadata") or {}).get("jncell")
        rec = out.last(cid) if cid else None
        cell["outputs"] = outputs(out, rec) if rec else []
        cell["execution_count"] = rec.get("execution_count") if rec else None
        if rec is None and "".join(cell.get("source") or "").strip():
            empty.append(cid or f"#{i + 1}")
    return nb, empty


def find_nbconvert(notebook: Path, explicit: str | None = None) -> str | None:
    """nbconvert: флаг, `JN_NBCONVERT`, рядом с питоном ядра/сайдкара, иначе PATH."""
    if explicit or os.environ.get("JN_NBCONVERT"):
        return explicit or os.environ["JN_NBCONVERT"]
    try:
        rt = json.loads((OutDir(notebook).base / RUNTIME_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rt = {}
    for py in (rt.get("kernel_python"), rt.get("sidecar_python")):
        if py:
            cand = Path(py).parent / "jupyter-nbconvert"
            if os.access(cand, os.X_OK):
                return str(cand)
    return shutil.which("jupyter-nbconvert")


def convert(notebook: Path, nb: dict[str, Any], nbconvert: str, *, pdf: bool, template: str | None) -> Path:
    """Собранный `build` ноутбук — в nbconvert. Результат рядом с ноутбуком, имя как у него."""
    to = "pdf" if pdf else "html"
    with tempfile.TemporaryDirectory(prefix="jn-export-") as tmp:
        src = Path(tmp) / notebook.name
        src.write_text(json.dumps(nb, ensure_ascii=False), encoding="utf-8")
        cmd = [nbconvert, "--to", "webpdf" if pdf else "html", "--output-dir", str(notebook.parent)]
        cmd += ["--no-input"] if pdf else ["--no-prompt"]
        if template:
            cmd += ["--template", template]
        proc = subprocess.run([*cmd, str(src)], capture_output=True, text=True)
        if proc.returncode != 0:
            tail = "\n".join(proc.stderr.strip().splitlines()[-15:])
            raise RuntimeError(f"nbconvert упал:\n{tail}")
    return notebook.with_suffix("." + to)
