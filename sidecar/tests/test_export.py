import base64
import json

from jupyter_nvim import export
from jupyter_nvim.outdir import OutDir


def _nb(tmp_path, cells):
    nb = tmp_path / "отчёт.ipynb"
    nb.write_text(json.dumps({"cells": cells, "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    return nb


def _code(cid, src="x = 1"):
    return {"cell_type": "code", "source": src, "metadata": {"jncell": cid} if cid else {},
            "outputs": [{"output_type": "stream", "name": "stdout", "text": "старое из Lab"}],
            "execution_count": 7}


def _run(out, cid, run_id=1, **rec):
    out.append({"cell_id": cid, "run_id": run_id, "status": "ok", "execution_count": 3, **rec})


def test_outputs_come_from_the_last_run_not_the_ipynb(tmp_path):
    nb = _nb(tmp_path, [{"cell_type": "markdown", "source": "# T", "metadata": {}}, _code("a3f9")])
    out = OutDir(nb)
    out.path_for("a3f9", 1, "txt").write_text("первый\n")
    _run(out, "a3f9", 1, outputs=[{"kind": "text", "path": "a3f9/1.txt"}])
    out.path_for("a3f9", 2, "txt").write_text("второй\n")
    _run(out, "a3f9", 2, outputs=[{"kind": "text", "path": "a3f9/2.txt"}])

    built, empty = export.build(nb)

    cell = built["cells"][1]
    assert cell["outputs"] == [{"output_type": "stream", "name": "stdout", "text": ["второй\n"]}]
    assert cell["execution_count"] == 3
    assert empty == []


def test_repr_replaces_its_text_and_keeps_the_print(tmp_path):
    nb = _nb(tmp_path, [_code("b1c2")])
    out = OutDir(nb)
    text = "до\n<IPython.core.display.HTML object>\nTraceback…\n"
    out.path_for("b1c2", 1, "txt").write_text(text)
    out.path_for("b1c2", 1, "repr.html").write_text("<b>жирно</b>")
    start = text.index("<IPython")
    _run(out, "b1c2", outputs=[{"kind": "text", "path": "b1c2/1.txt"}], reprs=["b1c2/1.repr.html"],
         result_span=[start, start + len("<IPython.core.display.HTML object>")])

    outs = export.build(nb)[0]["cells"][0]["outputs"]

    assert outs[0]["text"] == ["до\n", "Traceback…\n"]
    assert outs[1]["data"] == {"text/html": ["<b>жирно</b>"]}


def test_repr_alone_leaves_no_empty_stream(tmp_path):
    nb = _nb(tmp_path, [_code("b1c2")])
    out = OutDir(nb)
    out.path_for("b1c2", 1, "txt").write_text("<obj>\n")
    out.path_for("b1c2", 1, "repr.html").write_text("<b>x</b>")
    _run(out, "b1c2", outputs=[{"kind": "text", "path": "b1c2/1.txt"}], reprs=["b1c2/1.repr.html"],
         result_span=[0, 5])

    outs = export.build(nb)[0]["cells"][0]["outputs"]

    assert [o["output_type"] for o in outs] == ["display_data"]


def test_table_is_shown_by_its_repr_and_images_are_embedded(tmp_path):
    nb = _nb(tmp_path, [_code("d5e6")])
    out = OutDir(nb)
    out.path_for("d5e6", 1, "parquet").write_bytes(b"not read")
    out.path_for("d5e6", 1, "png").write_bytes(b"\x89PNG")
    out.path_for("d5e6", 1, "repr.html").write_text("<table>polars</table>")
    _run(out, "d5e6", outputs=[{"kind": "image", "path": "d5e6/1.png"},
                               {"kind": "table", "path": "d5e6/1.parquet"}], reprs=["d5e6/1.repr.html"])

    outs = export.build(nb)[0]["cells"][0]["outputs"]

    assert outs[0]["data"] == {"image/png": base64.b64encode(b"\x89PNG").decode()}
    assert outs[1]["data"] == {"text/html": ["<table>polars</table>"]}
    assert len(outs) == 2, "таблица с repr второй раз не рисуется"


def test_cell_without_runs_is_reported_and_emptied(tmp_path):
    nb = _nb(tmp_path, [_code(None), _code("e7f8", src="")])

    built, empty = export.build(nb)

    assert [c["outputs"] for c in built["cells"]] == [[], []]
    assert empty == ["#1"], "пустая ячейка без прогонов — не пропуск"


def test_nbconvert_is_taken_next_to_the_kernel_python(tmp_path, monkeypatch):
    monkeypatch.delenv("JN_NBCONVERT", raising=False)
    nb = _nb(tmp_path, [])
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "jupyter-nbconvert").write_text("#!/bin/sh\n")
    (venv / "jupyter-nbconvert").chmod(0o755)
    out = OutDir(nb)
    out.base.mkdir(parents=True, exist_ok=True)
    (out.base / "runtime.json").write_text(json.dumps({"sidecar_python": str(venv / "python")}))

    assert export.find_nbconvert(nb) == str(venv / "jupyter-nbconvert")
    assert export.find_nbconvert(nb, "/x/nbc") == "/x/nbc"
