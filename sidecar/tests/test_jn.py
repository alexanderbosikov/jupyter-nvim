import json

import pytest

from jupyter_nvim import jn


class Nvim:
    """Подставной nvim: запоминает вызовы, отвечает заготовками по имени функции."""

    def __init__(self, **answers):
        self.calls = []
        self.answers = answers

    def __call__(self, sock, fn, args):
        self.calls.append((sock, fn, args))
        answer = self.answers.get(fn, {"ok": True})
        return answer(args) if callable(answer) else answer


@pytest.fixture(autouse=True)
def warned_dir(tmp_path, monkeypatch):
    # память «о чём уже предупредили» — в каталоге теста, а не в общем /tmp
    monkeypatch.setattr(jn, "_warned_path", lambda nb: tmp_path / "warned" / "nb.json")
    monkeypatch.setattr(jn, "_unsaved_path", lambda nb: tmp_path / "warned" / "nb.unsaved")


def found(sock="/s"):
    return lambda nb: (sock, [])


def test_socket_is_found_and_args_go_as_values(tmp_path, capsys):
    nb = tmp_path / "a.ipynb"
    nv = Nvim()
    old, new = tmp_path / "old", tmp_path / "new"
    old.write_text('print("x")\n')
    new.write_text("it's\nmulti-line\n")

    assert jn.main(["replace", str(nb), str(old), str(new)], call=nv, locate=found()) == 0

    sock, fn, args = nv.calls[0]
    assert (sock, fn) == ("/s", "edit_replace")
    # кавычки и переводы строк — как есть; перевод строки в конце файла срезан
    assert args == ['print("x")', "it's\nmulti-line", {"notebook": str(nb.resolve())}]


def test_explicit_sock_skips_search(tmp_path):
    nv = Nvim()

    def no_search(_):
        raise AssertionError("искать не должен")

    assert jn.main(["--sock", "/x", "open", str(tmp_path / "a.ipynb")], call=nv, locate=no_search) == 0
    assert nv.calls[0][0] == "/x"


def test_no_nvim_is_exit_4(tmp_path, capsys):
    assert jn.main(["open", str(tmp_path / "a.ipynb")], call=Nvim(), locate=lambda nb: (None, [])) == jn.NO_NVIM
    assert "спроси у человека" in capsys.readouterr().err


def test_refusal_is_exit_1_with_answer(tmp_path, capsys):
    nv = Nvim(edit_done={"ok": False, "reason": "no_claim"})
    assert jn.main(["done", str(tmp_path / "a.ipynb"), "3"], call=nv, locate=found()) == 1
    assert nv.calls[0][2] == [3]
    assert json.loads(capsys.readouterr().out)["reason"] == "no_claim"


def test_insert_place(tmp_path):
    nv = Nvim()
    f = tmp_path / "ins"
    f.write_text("```python\nx = 1\n```\n")
    jn.main(["insert", str(tmp_path / "a.ipynb"), str(f), "--before-heading", "## Ручные запросы"], call=nv, locate=found())
    opts = nv.calls[0][2][0]
    assert opts["before_heading"] == "## Ручные запросы"
    assert opts["text"] == "```python\nx = 1\n```"


def test_run_by_id_and_row_reports_cells_not_run(tmp_path, capsys):
    answers = iter([
        {"ok": True, "cell_id": "e93d", "run_id": 1, "kernel": {"since": "15:07:58"}, "not_run_above": None},
        {"ok": True, "cell_id": "f5a8", "run_id": 2, "kernel": {"since": "15:07:58"}, "not_run_above": ["345e"]},
    ])
    nv = Nvim(agent_run=lambda args: next(answers))

    code = jn.main(["run", str(tmp_path / "a.ipynb"), "e93d", "row:40", "--no-wait"], call=nv, locate=found())

    assert code == 0
    assert [c[2][0].get("cell") or c[2][0].get("row") for c in nv.calls] == ["e93d", 40]
    out = capsys.readouterr()
    assert out.out.strip() == "e93d:1 f5a8:2"
    assert "не выполнялись ячейки выше: 345e" in out.err


def test_run_stops_at_refusal(tmp_path, capsys):
    nv = Nvim(agent_run={"ok": False, "reason": "claimed", "msg": "заявка 3"})
    assert jn.main(["run", str(tmp_path / "a.ipynb"), "e93d", "f5a8"], call=nv, locate=found()) == 1
    assert len(nv.calls) == 1
    assert "claimed" in capsys.readouterr().err


def test_snapshot_brief_and_cell_filter(tmp_path, capsys):
    snap = {
        "notebook": "/w/a.ipynb", "kernel": {"state": "ready"}, "visible": True,
        "cells": [
            {"id": "e93d", "lang": "python", "start_row": 3, "end_row": 9, "heading": "### 02. Конверсия",
             "last": {"run_id": 4, "status": "ok", "kind": "table",
                      "outputs": [{"kind": "table", "path": "/o/e93d/4.parquet", "rows": 10, "cols": 2}]}, "stale": True},
            {"id": "f5a8", "lang": "python", "start_row": 12, "end_row": 14, "last": None},
        ],
    }
    nv = Nvim(snapshot=snap)
    jn.main(["snapshot", str(tmp_path / "a.ipynb"), "--brief", "--cell", "e93d"], call=nv, locate=found())
    out = capsys.readouterr().out
    assert "e93d python 3–9 · ### 02. Конверсия · #4 ok · table 10×2 · устарел" in out
    assert "f5a8" not in out


def test_pane_prints_shell_assignments(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("HERDR_PANE_ID", "wJ:p2")
    d = tmp_path / "nvim" / "jupyter" / "panes"
    d.mkdir(parents=True)
    (d / "wJ:p2.json").write_text(json.dumps({
        "/w/mda 1/01_eda.ipynb": {"socket": "/s1", "claim": 7, "at": 2},
        "/old/mda 1/01_eda.ipynb": {"socket": "/s0", "at": 1},
    }))

    assert jn.main(["pane", "mda 1/01_eda.ipynb"]) == 0
    assert capsys.readouterr().out.splitlines() == ["NB='/w/mda 1/01_eda.ipynb'", "SOCK=/s1", "CLAIM=7"]


def test_nvim_error_is_exit_4(tmp_path, capsys):
    def broken(sock, fn, args):
        raise jn.NvimError("в этом nvim старая сборка плагина")

    assert jn.main(["open", str(tmp_path / "a.ipynb")], call=broken, locate=found()) == jn.NO_NVIM
    assert "старая сборка" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", [["text"], ["snapshot"]])
def test_no_buffer_is_refusal(tmp_path, capsys, cmd):
    nv = Nvim(text={"ok": False, "reason": "no_buffer"}, snapshot={"ok": False, "reason": "no_buffer"})
    assert jn.main([cmd[0], str(tmp_path / "a.ipynb")], call=nv, locate=found()) == 1


def test_not_run_warning_once_per_kernel(tmp_path, capsys):
    answers = {"since": "15:07:58"}

    def agent_run(args):
        return {"ok": True, "cell_id": "f5a8", "run_id": 2, "kernel": {"since": answers["since"]},
                "not_run_above": answers.get("missing", ["345e"])}

    nv = Nvim(agent_run=agent_run)
    nb = str(tmp_path / "a.ipynb")
    run = lambda: (jn.main(["run", nb, "f5a8", "--no-wait"], call=nv, locate=found()), capsys.readouterr().err)[1]

    assert "345e" in run()
    assert run() == "", "второй прогон в том же ядре — без повтора"
    answers["missing"] = ["345e", "77aa"]
    assert run().strip().endswith("выше: 77aa"), "новая ячейка в списке — только она"
    answers["since"] = "16:00:00"
    assert "345e 77aa" in run(), "ядро перезапущено — заново"


def test_replace_with_inline_text(tmp_path):
    nv = Nvim()
    nb = tmp_path / "a.ipynb"
    jn.main(["replace", str(nb), "--old", "x = 1", "--new", 'x = "2"'], call=nv, locate=found())
    assert nv.calls[0][2][:2] == ["x = 1", 'x = "2"']


@pytest.mark.parametrize("argv", [["--old", "x"], ["old-file"], ["old-file", "--new", "y"]])
def test_replace_needs_both_of_one_kind(tmp_path, argv):
    with pytest.raises(SystemExit):
        jn.main(["replace", str(tmp_path / "a.ipynb"), *argv], call=Nvim(), locate=found())


def test_text_of_one_cell(tmp_path, capsys):
    text = "# t\n\n```python jncell=\"e93d\"\nx = 1\ny = 2\n```\n"
    snap = {"cells": [{"id": "e93d", "start_row": 4, "end_row": 5}]}
    nv = Nvim(text={"ok": True, "text": text}, snapshot=snap)
    assert jn.main(["text", str(tmp_path / "a.ipynb"), "--cell", "e93d"], call=nv, locate=found()) == 0
    assert capsys.readouterr().out == "x = 1\ny = 2\n"
    assert jn.main(["text", str(tmp_path / "a.ipynb"), "--cell", "zzzz"], call=nv, locate=found()) == 1


def test_unsaved_buffer_warned_once_per_edit_and_on_done(tmp_path, capsys):
    state = {"modified": True}
    nv = Nvim(modified=lambda args: {"ok": True, "modified": state["modified"]})
    nb = str(tmp_path / "a.ipynb")

    def edit():
        jn.main(["replace", nb, "--old", "a", "--new", "b"], call=nv, locate=found())
        return capsys.readouterr().err

    assert "буфер не сохранён" in edit()
    assert edit() == "", "вторая правка подряд — без повтора"
    jn.main(["done", nb, "3"], call=nv, locate=found())
    assert "буфер не сохранён" in capsys.readouterr().err, "после done — всегда"
    state["modified"] = False
    assert edit() == "", "сохранили — молчим"
    state["modified"] = True
    assert "буфер не сохранён" in edit(), "после :w новая правка — снова"


def test_history_lists_runs_oldest_first(tmp_path, capsys):
    from jupyter_nvim.outdir import OutDir

    nb = tmp_path / "a.ipynb"
    out = OutDir(nb)
    out.base.mkdir(parents=True)
    for run, status, ename in [(6, "error", "ProgrammingError"), (7, "ok", None)]:
        out.append({"cell_id": "e93d", "run_id": run, "status": status, "ename": ename, "kind": "text",
                    "path": f"e93d/{run}.txt", "duration_ms": 400, "started_at": "2026-10-28T07:00:00+00:00"})
    out.append({"cell_id": "f5a8", "run_id": 8, "status": "ok", "kind": "none"})

    assert jn.main(["history", str(nb), "e93d"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert "e93d #6 error ProgrammingError" in lines[0] and "e93d #7 ok" in lines[1]
    assert jn.main(["history", str(nb), "zzzz"]) == 1


def test_insert_run_runs_inserted_cells_and_passes_output_flags(tmp_path, monkeypatch, capsys):
    waited = []
    monkeypatch.setattr(jn.wait, "main", lambda argv: waited.append(argv) or 0)
    answers = iter([{"ok": True, "cell_id": "a1", "run_id": 1}, {"ok": True, "cell_id": "b2", "run_id": 4}])
    nv = Nvim(edit_insert={"ok": True, "cell_ids": ["a1", "b2"]}, agent_run=lambda args: next(answers),
              modified={"modified": False})
    f = tmp_path / "ins"
    f.write_text("```python\nx = 1\n```\n")

    code = jn.main(["insert", str(tmp_path / "a.ipynb"), str(f), "--at-end", "--run", "--all"], call=nv, locate=found())

    assert code == 0
    assert [c[2][0]["cell"] for c in nv.calls if c[1] == "agent_run"] == ["a1", "b2"]
    assert waited[0][1:3] == ["a1:1", "b2:4"]
    assert "--all" in waited[0]
    assert json.loads(capsys.readouterr().out.splitlines()[0])["cell_ids"] == ["a1", "b2"]


def test_insert_without_run_does_not_run(tmp_path):
    nv = Nvim(edit_insert={"ok": True, "cell_ids": ["a1"]}, modified={"modified": False})
    f = tmp_path / "ins"
    f.write_text("```python\nx = 1\n```\n")
    assert jn.main(["insert", str(tmp_path / "a.ipynb"), str(f), "--at-end"], call=nv, locate=found()) == 0
    assert not [c for c in nv.calls if c[1] == "agent_run"]


def test_insert_run_with_prose_only(tmp_path, capsys):
    nv = Nvim(edit_insert={"ok": True, "cell_ids": []}, modified={"modified": False})
    f = tmp_path / "ins"
    f.write_text("## Раздел\n")
    assert jn.main(["insert", str(tmp_path / "a.ipynb"), str(f), "--at-end", "--run"], call=nv, locate=found()) == 0
    assert "запускать нечего" in capsys.readouterr().err


def test_run_passes_rows_to_wait(tmp_path, monkeypatch):
    waited = []
    monkeypatch.setattr(jn.wait, "main", lambda argv: waited.append(argv) or 0)
    nv = Nvim(agent_run={"ok": True, "cell_id": "e93d", "run_id": 2})
    assert jn.main(["run", str(tmp_path / "a.ipynb"), "e93d", "--rows", "200"], call=nv, locate=found()) == 0
    assert waited[0][waited[0].index("--rows") + 1] == "200"


def test_save_calls_nvim_and_clears_unsaved_flag(tmp_path, capsys):
    flag = tmp_path / "warned" / "nb.unsaved"
    flag.parent.mkdir()
    flag.touch()
    nv = Nvim(save={"ok": True, "saved": True})
    assert jn.main(["save", str(tmp_path / "nb.ipynb")], call=nv, locate=found()) == 0
    assert json.loads(capsys.readouterr().out)["saved"] is True
    assert not flag.exists()


def test_brief_shows_finished_run_missing_on_disk():
    """Прогон кончился, а в индекс не лёг — показывать прошлый с диска нельзя."""
    snap = {"notebook": "a.ipynb", "kernel": {"state": "ready"}, "cells": [
        {"id": "fc27", "lang": "python", "start_row": 1, "end_row": 3,
         "last": {"run_id": 11, "status": "ok", "kind": "text"},
         "live": {"run_id": 12, "status": "ok", "lines": 1}},
    ]}
    line = jn.brief(snap).splitlines()[1]
    assert "#12 ok (на диске нет)" in line
    assert "#11" not in line


def test_wait_pins_a_bare_cell_to_its_live_run(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(jn.wait, "main", lambda argv: seen.append(argv) or 0)
    out = jn.OutDir((tmp_path / "a.ipynb").resolve())
    out.base.mkdir(parents=True)
    for cell in ("026b", "2a83"):
        out.append({"cell_id": cell, "run_id": 8, "status": "ok", "started_at": "2026-10-15T07:00:00+00:00"})
    nv = Nvim(snapshot={"cells": [{"id": "026b", "running": True, "live": {"run_id": 9, "status": "queued"}},
                                  {"id": "2a83", "live": None}]})
    assert jn.main(["--sock", "/s", "wait", str(tmp_path / "a.ipynb"), "026b", "2a83", "f35f:3"], call=nv) == 0
    assert seen[0][1:4] == ["026b:9", "2a83", "f35f:3"]


def test_wait_asks_nvim_only_when_disk_already_has_a_run(tmp_path, monkeypatch):
    monkeypatch.setattr(jn.wait, "main", lambda argv: 0)
    nv = Nvim()
    assert jn.main(["wait", str(tmp_path / "a.ipynb"), "026b"], call=nv, locate=found()) == 0
    assert nv.calls == []


def test_wait_without_nvim_falls_back_to_disk(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(jn.wait, "main", lambda argv: seen.append(argv) or 0)
    out = jn.OutDir((tmp_path / "a.ipynb").resolve())
    out.base.mkdir(parents=True)
    out.append({"cell_id": "026b", "run_id": 8, "status": "ok", "started_at": "2026-10-15T07:00:00+00:00"})
    assert jn.main(["wait", str(tmp_path / "a.ipynb"), "026b"], call=Nvim(), locate=found(None)) == 0
    assert seen[0][1] == "026b"


def test_interrupt_waits_for_the_interrupted_cell(tmp_path, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(jn.wait, "main", lambda argv: seen.append(argv) or jn.wait.FAILED)
    nv = Nvim(agent_interrupt={"ok": True, "interrupted": {"cell_id": "e93d", "run_id": 4}, "dropped": ["f5a8:5"]})
    assert jn.main(["interrupt", str(tmp_path / "a.ipynb"), "e93d"], call=nv, locate=found()) == 0
    assert nv.calls[0][1:] == ("agent_interrupt", [{"notebook": str((tmp_path / "a.ipynb").resolve()), "cell": "e93d"}])
    assert seen[0][1] == "e93d:4"
    assert '"dropped": ["f5a8:5"]' in capsys.readouterr().out


def test_interrupt_refusal_and_nothing_running(tmp_path, monkeypatch):
    monkeypatch.setattr(jn.wait, "main", lambda argv: pytest.fail("ждать нечего"))
    nb = str(tmp_path / "a.ipynb")
    assert jn.main(["interrupt", nb, "e93d"], call=Nvim(agent_interrupt={"ok": False, "reason": "not_running"}),
                   locate=found()) == 1
    assert jn.main(["interrupt", nb], call=Nvim(agent_interrupt={"ok": True, "dropped": []}), locate=found()) == 0


def _disk(tmp_path, cell="0ea1", run=157, socket=None):
    out = jn.OutDir((tmp_path / "a.ipynb").resolve())
    out.base.mkdir(parents=True, exist_ok=True)
    (out.base / "0ea1").mkdir(exist_ok=True)
    (out.base / "0ea1" / f"{run}.txt").write_text("✓ сборка: 4 шаг(ов)\n")
    out.append({"cell_id": cell, "run_id": run, "status": "ok", "started_at": "2026-10-15T07:00:00+00:00",
                "kind": "text", "path": f"0ea1/{run}.txt"})
    if socket:
        (out.base / "runtime.json").write_text(json.dumps({"socket": str(socket), "kernel_pid": __import__("os").getpid()}))
    return out


def test_show_of_a_running_cell_says_so_instead_of_the_old_result(tmp_path, capsys):
    sock = tmp_path / "nv.sock"
    sock.write_text("")
    _disk(tmp_path, socket=sock)
    nv = Nvim(snapshot={"cells": [{"id": "0ea1", "running": True,
                                   "live": {"run_id": 160, "status": "running", "tail": "шаг 2/4"}}]})
    assert jn.main(["show", str(tmp_path / "a.ipynb"), "0ea1"], call=nv) == 1
    out = capsys.readouterr().out
    assert nv.calls[0][0] == str(sock)
    assert "0ea1 #160 running — итога ещё нет" in out and "--run 157" in out and "шаг 2/4" in out
    assert "сборка" not in out
    assert jn.main(["path", str(tmp_path / "a.ipynb"), "0ea1", "--kind", "text"], call=nv) == 1


def test_show_with_run_or_idle_cell_reads_disk(tmp_path, capsys):
    sock = tmp_path / "nv.sock"
    sock.write_text("")
    _disk(tmp_path, socket=sock)
    busy = Nvim(snapshot={"cells": [{"id": "0ea1", "running": True, "live": {"run_id": 160, "status": "running"}}]})
    assert jn.main(["show", str(tmp_path / "a.ipynb"), "0ea1", "--run", "157"], call=busy) == 0
    assert busy.calls == []
    idle = Nvim(snapshot={"cells": [{"id": "0ea1", "live": None}]})
    assert jn.main(["show", str(tmp_path / "a.ipynb"), "0ea1"], call=idle) == 0
    assert "сборка" in capsys.readouterr().out


def test_show_without_kernel_does_not_look_for_nvim(tmp_path, capsys):
    _disk(tmp_path)
    nv = Nvim()
    assert jn.main(["show", str(tmp_path / "a.ipynb"), "0ea1"], call=nv) == 0
    assert nv.calls == []
