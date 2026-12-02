"""`jn-wait <ноутбук> <ячейка>[:<прогон>] ...` — дождаться конца прогонов и напечатать итог.

Для агента: после `agent_run` он запускает это в фоне и узнаёт о конце по завершению
процесса, а не опросом снимка в своём контексте. Читает только `.jupyter-out/` — nvim и
сайдкар не нужны.

На каждую ячейку одна строка, по мере того как они заканчиваются:

    af4b #3 ok · text · 1.2s · /w/.jupyter-out/01_eda/af4b/3.txt
    13ca #4 ok · table 1204×8 · 0.0s · cache · /w/.jupyter-out/01_eda/13ca/4.parquet · print: …/13ca/4.txt
    5e1d #5 error ProgrammingError · 0.4s · /w/.jupyter-out/01_eda/5e1d/5.txt

Под строкой итога, с отступом, — начало вывода (`--no-preview` — без него): голова
таблицы CSV-ом, текст без пустых строк и рамок — первые строки и последние, где обычно итог
или ошибка. Целиком — `jn show`, или сразу здесь: `--rows N` / `--all` печатают вывод
так же, как `jn show`.

Пути абсолютные. `cache` — запрос взят из кэша nb_utils (в выводе есть «✓ из кэша»): 0.0s
не значит, что запрос пустой или не выполнялся.

Код возврата: 0 — все ok; 1 — хоть одна error/aborted; 2 — истёк таймаут; 3 — ядро
умерло (или так и не поднялось за `--start-grace`), а прогона на диске так и нет.

Номер прогона считается в nvim заново после каждого его перезапуска, поэтому `af4b:1`
сегодня и `af4b:1` позавчера — разные прогоны. Засчитываются только записи, начатые не
раньше, чем поднято текущее ядро (`started_at` в `runtime.json`).

Ячейка без номера — «её прогон»: идёт или в очереди — ждём его (номер узнаёт `jn wait`
у nvim); нет — сразу печатаем последний законченный под этим ядром; не было ни одного —
ждём первый. `--next` — ждать следующий новый прогон, даже если прошлый уже есть
(например, пока пользователь сам запустит ячейку).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import peek
from .outdir import DEFAULT_DIR, RUNTIME_FILE, OutDir

OK, FAILED, TIMEOUT, GONE = 0, 1, 2, 3


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    # runtime.json пишет местное время без пояса, индекс — UTC с поясом
    return t.astimezone() if t.tzinfo is None else t


def _runtime(out: OutDir) -> dict[str, Any] | None:
    try:
        return json.loads((out.base / RUNTIME_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def _key(rec: dict[str, Any]) -> tuple:
    return rec.get("cell_id"), rec.get("run_id"), rec.get("started_at")


# что печатает nb_utils, когда run_query отдаёт результат из кэша, а не из базы
CACHE_MARK = "✓ из кэша"


def _cached(out: OutDir, rec: dict[str, Any]) -> bool:
    rels = [rec.get("text"), rec.get("path") if rec.get("kind") == "text" else None]
    for rel in filter(None, rels):
        try:
            with open(out.base / rel, encoding="utf-8", errors="replace") as f:
                if CACHE_MARK in f.read(8192):
                    return True
        except OSError:
            pass
    return False


def summary(rec: dict[str, Any], out: OutDir, paths: bool = True) -> str:
    head = f"{rec.get('cell_id')} #{rec.get('run_id')} {rec.get('status')}"
    if rec.get("ename"):
        head += f" {rec['ename']}"
    parts = [head]
    kind = rec.get("kind")
    if kind == "table":
        parts.append(f"table {rec.get('rows')}×{rec.get('cols')}")
    elif kind and kind != "none" and not rec.get("ename"):
        parts.append(kind)
    if rec.get("duration_ms") is not None:
        parts.append(f"{rec['duration_ms'] / 1000:.1f}s")
    if _cached(out, rec):
        parts.append("cache")
    if paths and rec.get("path"):
        parts.append(str(out.base / rec["path"]))
    if paths and rec.get("text"):
        parts.append(f"print: {out.base / rec['text']}")
    return " · ".join(parts)


def _last_finished(out: OutDir, want: dict[str, int | None]) -> dict[str, int]:
    """Ячейки без `:прогон` → номер их последнего законченного прогона под текущим ядром."""
    runtime = _runtime(out)
    since = _time(runtime.get("started_at")) if runtime else None
    last: dict[str, int] = {}
    for rec in out.records():
        cell = rec.get("cell_id")
        if cell not in want or want[cell] is not None:
            continue
        started = _time(rec.get("started_at"))
        if since and started and started < since:
            continue
        last[cell] = rec.get("run_id")
    return last


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="jn-wait", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("notebook", type=Path)
    ap.add_argument("cells", nargs="+", metavar="ячейка[:прогон]")
    ap.add_argument("--timeout", type=float, default=3600, help="секунд, дефолт 3600")
    ap.add_argument("--dir", default=DEFAULT_DIR, help=f"каталог выводов (дефолт {DEFAULT_DIR})")
    ap.add_argument("--start-grace", type=float, default=120, help="секунд ждать, пока ядро поднимется; дефолт 120")
    ap.add_argument("--no-preview", action="store_true", help="без начала вывода под строкой итога")
    ap.add_argument("--rows", type=int, default=None, help="вывод как у jn show: столько строк таблицы")
    ap.add_argument("--all", action="store_true", help="вывод как у jn show --all: таблица и текст целиком")
    ap.add_argument("--next", action="store_true",
                    help="ячейка без номера: ждать следующий новый прогон, а не печатать последний")
    ap.add_argument("--poll", type=float, default=1.0, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    out = OutDir(args.notebook, args.dir)
    want: dict[str, int | None] = {}
    for spec in args.cells:
        cell, _, run = spec.partition(":")
        want[cell] = int(run) if run else None

    seen = {_key(r) for r in out.records()}
    if not args.next:
        want.update(_last_finished(out, want))
    deadline = time.monotonic() + args.timeout
    code = OK
    gone = False
    ever_up = False
    start_deadline = time.monotonic() + args.start_grace
    while True:
        runtime = _runtime(out)
        since = _time(runtime.get("started_at")) if runtime else None
        for rec in out.records():
            cell = rec.get("cell_id")
            if cell not in want:
                continue
            run = want[cell]
            if run is None:
                if _key(rec) in seen:
                    continue
            else:
                if rec.get("run_id") != run:
                    continue
                started = _time(rec.get("started_at"))
                if since and started and started < since:
                    continue  # тот же номер из прошлой жизни nvim
            print(summary(rec, out), flush=True)
            if args.rows is not None or args.all:
                body = peek.show(out, rec, rows=0 if args.all else args.rows, max_text=0 if args.all else 400)
                if body:
                    print(body, flush=True)
            elif not args.no_preview:
                for line in peek.preview_lines(out, rec):
                    print(line, flush=True)
            if rec.get("status") != "ok":
                code = FAILED
            del want[cell]
        if not want:
            return code
        if runtime is not None:
            ever_up = True
        # Ядра ещё не было — оно, скорее всего, поднимается: первый `agent_run` стартует
        # его сам, и runtime.json появляется через секунды. Умершим считаем ядро, которое
        # было и пропало, или которого так и не дождались за `--start-grace`.
        starting = not ever_up and time.monotonic() < start_deadline
        if not starting and (runtime is None or not _alive(runtime.get("kernel_pid"))):
            # ещё один круг: запись могла лечь между чтением индекса и проверкой ядра
            if gone:
                print(f"ядра нет, прогона не дождаться: {', '.join(want)}", file=sys.stderr)
                return GONE
            gone = True
            continue
        if time.monotonic() >= deadline:
            print(f"таймаут {args.timeout:.0f}s, не закончились: {', '.join(want)}", file=sys.stderr)
            return TIMEOUT
        time.sleep(args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
