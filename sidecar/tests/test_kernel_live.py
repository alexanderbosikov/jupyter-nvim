"""Интеграционные тесты против настоящего ipykernel. ARCHITECTURE.md §9.

Ядро — обычный подпроцесс, nvim здесь не участвует. Ожидания — по событиям, а не по sleep:
`sink.wait(...)` крутится до появления нужного сообщения, иначе тесты флаки по определению.
"""

import io

import pytest
from conftest import Sink, wait_until

from jupyter_nvim.kernel import KernelSession
from jupyter_nvim.outdir import OutDir
from jupyter_nvim.progress import TEXT_TQDM_SOURCE
from jupyter_nvim.protocol import ErrCode, Ev, ExecStatus, KernelState
from jupyter_nvim.router import Router
from jupyter_nvim.rpc import Rpc, RpcError

PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


def is_ready(msgs):
    return any(
        m.get("ev") == Ev.KERNEL_STATE and m["data"].get("state") == KernelState.READY
        for m in msgs
    )


def done_for(cell_id):
    def pred(msgs):
        return any(m.get("ev") == Ev.EXEC_DONE and m.get("cell_id") == cell_id for m in msgs)

    return pred


def pick(msgs, ev, cell_id=None):
    return [m for m in msgs if m.get("ev") == ev and (cell_id is None or m.get("cell_id") == cell_id)]


def stream_text(msgs, cell_id):
    lines = []
    for m in pick(msgs, Ev.STREAM, cell_id):
        for op in m["data"]["ops"]:
            if op["op"] == "append":
                lines.append(op["text"])
            else:
                lines[-1:] = [op["text"]]
    return "\n".join(lines)


@pytest.fixture
def live(tmp_path):
    """Поднимает настоящее ядро и гарантированно гасит его после теста."""
    started = []

    def start(
        env=None, with_outdir=True, history_limit=5, text_progress=True, kernel_python=None, retina=True
    ):
        sink = Sink()
        rpc = Rpc(stdin=io.StringIO(""), stdout=sink)
        outdir = OutDir(tmp_path / "отчёт.md") if with_outdir else None
        session = KernelSession(
            rpc, Router(), outdir_for=lambda: outdir, poll=0.05, history_limit=history_limit
        )
        session.start(
            kernel_name="python3",
            env=env,
            text_progress=text_progress,
            kernel_python=kernel_python,
            retina=retina,
        )
        started.append(session)
        sink.wait(is_ready, what="kernel.state=ready")
        return session, sink, outdir

    yield start
    for session in started:
        try:
            session.shutdown()
        except Exception:
            pass


def test_execute_prints_and_finishes(live):
    session, sink, _ = live()
    session.execute("a3f9", 1, "print('привет')")

    msgs = sink.wait(done_for("a3f9"), what="exec.done")

    assert stream_text(msgs, "a3f9") == "привет"
    (started,) = pick(msgs, Ev.EXEC_STARTED, "a3f9")
    assert started["data"]["msg_id"]
    (done,) = pick(msgs, Ev.EXEC_DONE, "a3f9")
    assert done["data"]["status"] == ExecStatus.OK
    assert done["data"]["execution_count"] == 1
    assert done["data"]["duration_ms"] >= 0
    assert done["run_id"] == 1


def test_result_of_last_expression(live):
    session, sink, _ = live()
    session.execute("a3f9", 1, "2 + 2")

    msgs = sink.wait(done_for("a3f9"))

    (result,) = pick(msgs, Ev.RESULT, "a3f9")
    assert result["data"] == {"kind": "text", "text": "4"}


def test_error_carries_ename_and_clean_traceback(live):
    session, sink, _ = live()
    session.execute("a3f9", 1, "1 / 0")

    msgs = sink.wait(done_for("a3f9"))

    (err,) = pick(msgs, Ev.EXEC_ERROR, "a3f9")
    assert err["data"]["ename"] == "ZeroDivisionError"
    assert err["data"]["traceback"], "трейсбек не должен быть пустым"
    assert not any("\x1b" in line for line in err["data"]["traceback"]), "ANSI должен быть снят"
    (done,) = pick(msgs, Ev.EXEC_DONE, "a3f9")
    assert done["data"]["status"] == ExecStatus.ERROR


def test_two_cells_in_flight_never_mix(live):
    """Тест-лист §10: две ячейки в очереди."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "import time\nprint('первая')\ntime.sleep(0.3)\nprint('ещё первая')")
    session.execute("b7e1", 2, "print('вторая')")

    msgs = sink.wait(
        lambda ms: done_for("a3f9")(ms) and done_for("b7e1")(ms), what="оба exec.done"
    )

    assert stream_text(msgs, "a3f9") == "первая\nещё первая"
    assert stream_text(msgs, "b7e1") == "вторая"
    assert all(m["run_id"] == 1 for m in pick(msgs, Ev.STREAM, "a3f9"))
    assert all(m["run_id"] == 2 for m in pick(msgs, Ev.STREAM, "b7e1"))


def test_progress_bar_stays_one_line(live):
    """Тест-лист §10: `\\r` в потоке вывода."""
    session, sink, _ = live()
    session.execute(
        "a3f9",
        1,
        "import sys\nfor i in range(5):\n    sys.stdout.write(f'\\r[{i}]')\n    sys.stdout.flush()\n",
    )

    msgs = sink.wait(done_for("a3f9"))

    ops = [op for m in pick(msgs, Ev.STREAM, "a3f9") for op in m["data"]["ops"]]
    assert [op["op"] for op in ops].count("append") == 1, ops
    assert ops[-1]["text"] == "[4]"


def test_late_output_lands_on_its_own_cell_when_nothing_else_runs(live):
    """Вывод из фонового потока, напечатанный уже после `idle`."""
    session, sink, _ = live()
    session.execute(
        "a3f9",
        1,
        "import threading\nthreading.Timer(0.4, lambda: print('ФОН')).start()\nprint('тело')",
    )
    sink.wait(done_for("a3f9"))

    msgs = sink.wait(
        lambda ms: any(m.get("ev") == Ev.STREAM and m["data"].get("late") for m in ms),
        what="поздний stream",
    )

    late = [m for m in msgs if m.get("ev") == Ev.STREAM and m["data"].get("late")]
    assert all(m["cell_id"] == "a3f9" and m["run_id"] == 1 for m in late)
    assert any("ФОН" in op["text"] for m in late for op in m["data"]["ops"])


def test_background_output_is_stolen_by_the_running_cell(live):
    """Граница, которую маршрутизация по msg_id не лечит — и это не наш баг.

    Если фоновый поток печатает, пока выполняется ДРУГАЯ ячейка, ipykernel сам ставит в
    `parent_header` идентификатор текущего запроса. Клиент не может это различить: у Jupyter Lab
    ровно то же поведение. Проверено на ipykernel 7.3.0; тест фиксирует факт, чтобы изменение
    в ядре не прошло незамеченным.
    """
    session, sink, _ = live()
    session.execute(
        "a3f9",
        1,
        "import threading\nthreading.Timer(0.5, lambda: print('ФОН')).start()\nprint('тело')",
    )
    sink.wait(done_for("a3f9"))

    session.execute("b7e1", 2, "import time\ntime.sleep(1.5)\nprint('вторая')")
    msgs = sink.wait(done_for("b7e1"), what="exec.done второй ячейки")

    assert "ФОН" in stream_text(msgs, "b7e1"), "поведение ядра изменилось — перечитать §4.4"
    assert not any(m["data"].get("late") for m in pick(msgs, Ev.STREAM, "b7e1"))


def test_clean_run_produces_no_orphans(live):
    """orphan — только настоящая аномалия маршрутизации.

    Служебное (`iopub_welcome`, `execute_input`, проба stdin) и вывод самого ядра без родителя
    (баннер «running over TCP without encryption») аномалией не являются.
    """
    session, sink, _ = live()
    session.execute("a3f9", 1, "print('ок')")

    msgs = sink.wait(done_for("a3f9"))

    assert pick(msgs, Ev.ORPHAN) == []


def test_kernel_own_output_is_reported_as_a_log(live):
    """Вывод ядра без родителя не теряется молча — уходит наверх как log уровня kernel."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "print('ок')")
    sink.wait(done_for("a3f9"))

    kernel_logs = [m for m in sink.messages() if m.get("ev") == Ev.LOG and m["data"].get("level") == "kernel"]
    assert all(m["data"]["msg"] for m in kernel_logs)


def test_display_data_image_goes_to_a_file(live):
    session, sink, outdir = live()
    session.execute(
        "a3f9",
        1,
        f"from IPython.display import publish_display_data\n"
        f"publish_display_data({{'image/png': '{PNG_1X1}'}})",
    )

    msgs = sink.wait(done_for("a3f9"))

    (disp,) = pick(msgs, Ev.DISPLAY, "a3f9")
    assert disp["data"]["kind"] == "image"
    path = outdir.path_for("a3f9", 1, "png")
    assert path.read_bytes().startswith(b"\x89PNG")


def test_stdin_roundtrip(live):
    """Тест-лист §10: `input()` в ячейке."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "имя = input('кто: ')\nprint(f'привет, {имя}')")

    sink.wait(lambda ms: pick(ms, Ev.INPUT_REQUEST), what="input_request")
    (req,) = pick(sink.messages(), Ev.INPUT_REQUEST)
    assert req["data"]["prompt"] == "кто: "
    assert req["cell_id"] == "a3f9"

    session.stdin_reply("Мир")
    msgs = sink.wait(done_for("a3f9"))

    assert "привет, Мир" in stream_text(msgs, "a3f9")


def test_env_reaches_the_kernel(live):
    """Этим путём ядру передаются флаги, которые библиотеки читают при импорте."""
    session, sink, _ = live(env={"JN_TEST_FLAG": "42"})
    session.execute("a3f9", 1, "import os\nprint(os.environ.get('JN_TEST_FLAG'))")

    msgs = sink.wait(done_for("a3f9"))

    assert stream_text(msgs, "a3f9") == "42"


def test_kernel_death_aborts_active_runs(live):
    """Тест-лист §10: ядро умерло."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)")

    msgs = sink.wait(
        lambda ms: any(
            m.get("ev") == Ev.KERNEL_STATE and m["data"].get("state") == KernelState.DEAD
            for m in ms
        ),
        what="kernel.state=dead",
    )

    (done,) = pick(msgs, Ev.EXEC_DONE, "a3f9")
    assert done["data"]["status"] == ExecStatus.ABORTED
    assert len(session.router) == 0


def test_restart_clears_namespace_and_returns_to_ready(live):
    """Тест-лист §10: рестарт ядра."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "x = 41")
    sink.wait(done_for("a3f9"))

    report = session.restart()
    wait_until(
        lambda: session.state()["state"] == KernelState.READY, what="ready после рестарта"
    )

    assert report["aborted"] == 0

    session.execute("b7e1", 2, "print(globals().get('x'))")
    msgs = sink.wait(done_for("b7e1"))

    assert stream_text(msgs, "b7e1") == "None"


def test_interrupt_closes_the_whole_queue(live):
    """Тест-лист §10: прерывание при нескольких ячейках в очереди."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "import sys, time\nprint('пошла', flush=True)\ntime.sleep(60)")
    session.execute("b7e1", 2, "print('вторая')")

    sink.wait(lambda ms: "пошла" in stream_text(ms, "a3f9"), what="тело первой ячейки пошло")
    session.interrupt()

    msgs = sink.wait(
        lambda ms: done_for("a3f9")(ms) and done_for("b7e1")(ms), what="оба прогона закрыты"
    )

    first = pick(msgs, Ev.EXEC_DONE, "a3f9")[0]["data"]["status"]
    second = pick(msgs, Ev.EXEC_DONE, "b7e1")[0]["data"]["status"]
    assert first in (ExecStatus.ERROR, ExecStatus.ABORTED), first
    assert second == ExecStatus.ABORTED, second
    assert len(session.router) == 0


def test_shutdown_removes_the_connection_file(live):
    """В ~/Library/Jupyter/runtime/ 85 брошенных kernel-*.json — за собой убираем."""
    session, sink, _ = live()
    conn = session._km.connection_file
    session.shutdown()

    import os

    assert not os.path.exists(conn)


def test_execute_is_refused_before_the_kernel_is_ready():
    """§6.2: гард встроен в конструкцию, а не прикручен как в §12 п.1 идеи."""
    sink = Sink()
    session = KernelSession(Rpc(stdin=io.StringIO(""), stdout=sink), Router())
    session._km = object()
    session._state = KernelState.STARTING

    with pytest.raises(RpcError) as e:
        session.execute("a3f9", 1, "1+1")

    assert e.value.code == ErrCode.KERNEL_NOT_READY
    assert e.value.extra["state"] == KernelState.STARTING


# --- шаг 2: результат-таблица, персистенс, CLI ---


def test_dataframe_result_becomes_a_table_on_disk(live):
    session, sink, outdir = live()
    session.execute("a3f9", 1, "import polars as pl\npl.DataFrame({'a': [1, 2, 3], 'b': ['x', 'y', 'z']})")

    msgs = sink.wait(done_for("a3f9"))

    tables = [m for m in pick(msgs, Ev.RESULT, "a3f9") if m["data"]["kind"] == "table"]
    assert len(tables) == 1
    data = tables[0]["data"]
    assert data["rows"] == 3 and data["cols"] == 2
    assert data["schema"] == [["a", "Int64"], ["b", "String"]]
    assert outdir.path_for("a3f9", 1, "parquet").exists()

    record = outdir.last("a3f9")
    assert record["kind"] == "table"
    assert record["path"] == "a3f9/1.parquet", "в индексе путь относительный (§7)"
    assert record["status"] == "ok"
    assert len(record["code_sha"]) == 8


def test_print_before_table_is_kept_next_to_it(live):
    """Сводка `print(...)` над итоговым фреймом — тоже вывод, и на диске она не теряется."""
    session, sink, outdir = live()
    session.execute(
        "5e1d", 1, "import polars as pl\nprint('строк всего: 3')\npl.DataFrame({'a': [1, 2, 3]})"
    )
    sink.wait(done_for("5e1d"))

    record = outdir.last("5e1d")
    assert record["kind"] == "table"
    assert record["text"] == "5e1d/1.txt"  # тот же файл, что текстовый вывод в outputs
    assert "строк всего: 3" in (outdir.base / record["text"]).read_text(encoding="utf-8")


def test_table_without_print_has_no_text(live):
    session, sink, outdir = live()
    session.execute("6f2e", 1, "import polars as pl\npl.DataFrame({'a': [1]})")
    sink.wait(done_for("6f2e"))
    assert "text" not in outdir.last("6f2e")


def test_named_dataframe_via_result_expr(live):
    """Путь для `%%sql`: имя переменной разбирает Lua и присылает в result_expr."""
    session, sink, outdir = live()
    session.execute(
        "b7e1", 4, "import polars as pl\ndf = pl.DataFrame({'q': [1] * 5})", result_expr="df"
    )

    msgs = sink.wait(done_for("b7e1"))

    (table,) = [m for m in pick(msgs, Ev.RESULT, "b7e1") if m["data"]["kind"] == "table"]
    assert table["data"]["rows"] == 5
    assert outdir.path_for("b7e1", 4, "parquet").exists()


def test_cell_without_result_does_not_inherit_previous_table(live):
    """`_` в IPython — последний Out, и ячейка, вернувшая None, его не сбрасывает."""
    session, sink, outdir = live()
    session.execute("068d", 1, "import polars as pl\npl.DataFrame({'a': [1, 2, 3]})")
    sink.wait(done_for("068d"))
    session.execute("2548", 2, "x = None\nx")

    msgs = sink.wait(done_for("2548"))

    assert not [m for m in pick(msgs, Ev.RESULT, "2548") if m["data"]["kind"] == "table"]
    assert not outdir.path_for("2548", 2, "parquet").exists()
    assert outdir.last("2548")["kind"] != "table"


def test_same_frame_shown_by_two_cells_is_a_table_in_both(live):
    session, sink, outdir = live()
    session.execute("a3f9", 1, "import polars as pl\ndf = pl.DataFrame({'a': [1]})\ndf")
    sink.wait(done_for("a3f9"))
    session.execute("b7e1", 2, "df")
    sink.wait(done_for("b7e1"))

    assert outdir.last("b7e1")["kind"] == "table"


def test_named_frame_left_over_from_an_earlier_cell_is_not_dumped_again(live):
    """`%%sql` при ошибке или DDL не присваивает df_temp, а ячейка завершается ok."""
    session, sink, outdir = live()
    session.execute(
        "a3f9", 1, "import polars as pl\ndf_temp = pl.DataFrame({'q': [1] * 5})", result_expr="df_temp"
    )
    sink.wait(done_for("a3f9"))
    session.execute("b7e1", 2, "print('❌ ошибка запроса')", result_expr="df_temp")
    sink.wait(done_for("b7e1"))
    session.execute("c0d2", 3, "df_temp = pl.DataFrame({'q': [2]})", result_expr="df_temp")
    sink.wait(done_for("c0d2"))

    assert outdir.last("a3f9")["kind"] == "table"
    assert not outdir.path_for("b7e1", 2, "parquet").exists()
    assert outdir.last("c0d2")["kind"] == "table"


def test_plain_result_produces_no_table(live):
    session, sink, outdir = live()
    session.execute("a3f9", 1, "2 + 2")

    msgs = sink.wait(done_for("a3f9"))

    assert not [m for m in pick(msgs, Ev.RESULT, "a3f9") if m["data"]["kind"] == "table"]
    assert not outdir.path_for("a3f9", 1, "parquet").exists()
    assert outdir.last("a3f9")["kind"] == "text"


def test_text_output_is_persisted_and_readable_without_nvim(live, capsys):
    """§4.6 идеи: результат ячейки читается снаружи, без редактора и без парсинга HTML."""
    from jupyter_nvim.cli import main

    session, sink, outdir = live()
    session.execute("a3f9", 7, "print('строка один')\nprint('строка два')")
    sink.wait(done_for("a3f9"))

    record = outdir.last("a3f9")
    assert record["kind"] == "text" and record["path"] == "a3f9/7.txt"

    rc = main([str(outdir.notebook), "a3f9"])

    assert rc == 0
    assert capsys.readouterr().out == "строка один\nстрока два\n"


def test_error_traceback_lands_in_the_index(live):
    session, sink, outdir = live()
    session.execute("a3f9", 1, "1 / 0")
    sink.wait(done_for("a3f9"))

    record = outdir.last("a3f9")

    assert record["status"] == "error"
    assert record["ename"] == "ZeroDivisionError"
    assert "ZeroDivisionError" in (outdir.base / record["path"]).read_text(encoding="utf-8")


def test_history_is_pruned_to_the_limit(live):
    """§13.1 идеи: история прогонов ячейки живёт, но не растёт бесконечно."""
    session, sink, outdir = live(history_limit=2)
    for run in range(1, 6):
        session.execute("a3f9", run, f"print({run})")
        sink.wait(
            lambda ms, r=run: any(
                m.get("ev") == Ev.EXEC_DONE and m.get("run_id") == r for m in ms
            ),
            what=f"exec.done прогона {run}",
        )

    runs = [r["run_id"] for r in outdir.records("a3f9")]

    assert runs == [4, 5]
    assert not (outdir.base / "a3f9" / "1.txt").exists(), "файлы обрезанных прогонов удаляются"
    assert (outdir.base / "a3f9" / "5.txt").exists()


def test_huge_result_is_paged_not_rendered(live):
    """Тест-лист §10: таблица на 100k строк не должна рендериться целиком."""
    session, sink, outdir = live()
    session.execute("a3f9", 1, "import polars as pl\npl.DataFrame({'n': range(100_000)})")
    msgs = sink.wait(done_for("a3f9"), what="exec.done большой таблицы")

    (table,) = [m for m in pick(msgs, Ev.RESULT, "a3f9") if m["data"]["kind"] == "table"]
    assert table["data"]["rows"] == 100_000

    first = session.table_page(table["data"]["path"], offset=0, limit=50)
    assert len(first["rows"]) == 50 and first["truncated"] is True

    last = session.table_page(table["data"]["path"], offset=99_990, limit=50)
    assert [r[0] for r in last["rows"]][-1] == "99999"
    assert last["truncated"] is False

    beyond = session.table_page(table["data"]["path"], offset=10**9, limit=50)
    assert beyond["rows"] == [] and beyond["offset"] == 100_000


def test_print_and_two_images_are_all_persisted(live):
    """«Посчитал, напечатал, нарисовал»: на диске и текст, и обе картинки, по порядку."""
    session, sink, outdir = live()
    session.execute(
        "a3f9",
        1,
        "from IPython.display import publish_display_data\n"
        "print('mape 0.12')\n"
        f"publish_display_data({{'image/png': '{PNG_1X1}'}})\n"
        f"publish_display_data({{'image/png': '{PNG_1X1}'}})",
    )
    sink.wait(done_for("a3f9"))

    rec = outdir.last("a3f9")

    assert [o["kind"] for o in rec["outputs"]] == ["text", "image", "image"]
    assert (rec["kind"], rec["path"]) == ("image", "a3f9/1.png")
    assert rec["outputs"][2]["path"] == "a3f9/1-2.png"
    assert (outdir.base / "a3f9" / "1.txt").read_text(encoding="utf-8") == "mape 0.12\n"
    for o in rec["outputs"][1:]:
        assert (outdir.base / o["path"]).read_bytes().startswith(b"\x89PNG")


def test_animation_keeps_only_the_last_frame(live):
    """`clear_output(wait=True)` в цикле: на диске и в outputs — последний кадр, а не все."""
    session, sink, outdir = live()
    session.execute(
        "a3f9",
        1,
        "from IPython.display import clear_output, publish_display_data\n"
        "for _ in range(5):\n"
        "    clear_output(wait=True)\n"
        f"    publish_display_data({{'image/png': '{PNG_1X1}'}})",
    )
    sink.wait(done_for("a3f9"))

    rec = outdir.last("a3f9")

    assert [o["kind"] for o in rec["outputs"]] == ["image"]
    assert (outdir.base / rec["path"]).exists()
    assert sorted(p.name for p in (outdir.base / "a3f9").glob("1*.png")) == [rec["path"].split("/")[-1]]


def test_print_with_a_table_keeps_the_text_without_the_repr(live):
    """Таблица — главный вывод, print рядом; repr того же датафрейма в текст не идёт."""
    session, sink, outdir = live()
    session.execute("a3f9", 1, "import polars as pl\nprint('shares')\npl.DataFrame({'a': [1, 2]})")
    sink.wait(done_for("a3f9"))

    rec = outdir.last("a3f9")

    assert [o["kind"] for o in rec["outputs"]] == ["text", "table"]
    assert rec["kind"] == "table" and rec["rows"] == 2
    assert (outdir.base / rec["outputs"][0]["path"]).read_text(encoding="utf-8") == "shares\n"


PLOT_1X1 = "import matplotlib.pyplot as plt\nplt.figure(figsize=(1, 1))\nplt.plot([1, 2])\nplt.show()"


def _png_width(outdir, cell_id):
    import struct

    png = (outdir.base / outdir.last(cell_id)["path"]).read_bytes()
    return struct.unpack(">I", png[16:20])[0]


@pytest.mark.parametrize("retina, wide", [(True, True), (False, False)])
def test_retina_doubles_matplotlib_png(live, retina, wide):
    """График 1×1 дюйм: ~117 px шириной по умолчанию и вдвое больше с retina."""
    pytest.importorskip("matplotlib")
    session, sink, outdir = live(retina=retina)
    session.execute("a3f9", 1, PLOT_1X1)
    sink.wait(done_for("a3f9"))

    assert (_png_width(outdir, "a3f9") > 200) is wide


def test_relative_kernelspec_resolves_to_our_interpreter(live):
    """kernelspec с относительным argv не должен зависеть от внешнего PATH.

    У venv'ного `python3` в argv стоит просто "python": в чистом PATH такого бинарника
    может не быть вовсе, и ячейка падает ModuleNotFoundError на первом импорте. Ядро
    обязано подниматься тем же интерпретатором, что и сайдкар.
    """
    import sys as _sys

    session, sink, _ = live()
    session.execute("a3f9", 1, "import sys\nprint(sys.executable)")

    msgs = sink.wait(done_for("a3f9"))

    assert stream_text(msgs, "a3f9") == _sys.executable


def test_kernel_python_runs_the_kernel_on_that_interpreter(live, tmp_path):
    """Ядро из проектного venv: argv строится из `kernel_python`, kernelspec'и не участвуют.

    Второго окружения с ipykernel в тестах нет, поэтому «чужой» интерпретатор — обёртка
    над нашим: она метит окружение, и метка видна в ядре только если запущена именно она.
    Её каталог должен стоять первым в PATH ядра — `!python` в ячейке берёт python проекта.
    """
    import os as _os
    import sys as _sys

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    wrapper = venv_bin / "python"
    wrapper.write_text(f'#!/bin/sh\nJN_WRAPPED=1 exec "{_sys.executable}" "$@"\n')
    wrapper.chmod(0o755)

    session, sink, outdir = live(kernel_python=str(wrapper))
    session.execute(
        "a3f9", 1, "import os\nprint(os.environ.get('JN_WRAPPED'), os.environ['PATH'].split(os.pathsep)[0])"
    )

    msgs = sink.wait(done_for("a3f9"))

    assert stream_text(msgs, "a3f9") == f"1 {venv_bin}"
    runtime = (outdir.base / "runtime.json").read_text(encoding="utf-8")
    assert str(wrapper) in runtime
    assert _os.path.exists(wrapper)


def test_kernel_python_survives_restart(live, tmp_path):
    """Рестарт берёт spec через тот же менеджер — ядро не съезжает в окружение сайдкара."""
    import sys as _sys

    wrapper = tmp_path / "python"
    wrapper.write_text(f'#!/bin/sh\nJN_WRAPPED=1 exec "{_sys.executable}" "$@"\n')
    wrapper.chmod(0o755)

    session, sink, _ = live(kernel_python=str(wrapper))
    session.restart()
    wait_until(
        lambda: session.state()["state"] == KernelState.READY, what="ready после рестарта"
    )
    session.execute("b001", 1, "import os\nprint(os.environ.get('JN_WRAPPED'))")

    msgs = sink.wait(done_for("b001"))

    assert stream_text(msgs, "b001") == "1"


def test_polars_is_importable_in_the_kernel(live):
    """Следствие предыдущего: ядро видит те же пакеты, что и сайдкар."""
    session, sink, _ = live()
    session.execute("a3f9", 1, "import polars as pl\nprint(pl.__version__)")

    msgs = sink.wait(done_for("a3f9"))

    assert pick(msgs, Ev.EXEC_ERROR, "a3f9") == []
    assert stream_text(msgs, "a3f9") != ""

def test_runtime_file_marks_live_kernel(live):
    """След на диске нужен, чтобы опознать осиротевшее ядро: nvim нас не ждёт."""
    import json
    import os

    from jupyter_nvim.outdir import RUNTIME_FILE

    session, _sink, outdir = live()
    path = outdir.base / RUNTIME_FILE
    assert path.exists(), "пока ядро живо, след обязан быть"

    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["sidecar_pid"] == os.getpid()
    assert record["owner_pid"] == os.getppid()
    assert record["kernel_name"] == "python3"
    # сокета nvim в тесте нет: поле есть, но пустое
    assert "socket" in record and record["socket"] is None
    # connection-файл стоит в argv ядра: по нему сироту опознают среди чужих процессов
    assert record["connection_file"] == session.connection_file()
    # pid ядра должен быть настоящим и не нашим
    assert record["kernel_pid"] == session.kernel_pid()
    assert record["kernel_pid"] not in (None, os.getpid())
    os.kill(record["kernel_pid"], 0)  # живо: иначе ProcessLookupError

    session.shutdown(deadline=1.0)
    assert not path.exists(), "ядро погашено — след убран"


def test_shutdown_deadline_kills_stubborn_kernel(live):
    """Дедлайн — это гарантия. Ядро, игнорирующее shutdown_request, добивается сигналом."""
    import os
    import time

    session, _sink, _outdir = live()
    pid = session.kernel_pid()
    # ядро перестаёт отвечать на shutdown_request: обработчик SIGTERM тоже снят
    session.execute(
        code="import signal, os\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)",
        cell_id="0001",
        run_id=1,
    )
    time.sleep(0.5)

    started = time.monotonic()
    session.shutdown(deadline=1.0)
    spent = time.monotonic() - started

    assert spent < 4.0, f"дедлайн не сработал: гасили {spent:.1f} с"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError(f"ядро {pid} выжило после shutdown с дедлайном")


def test_attach_keeps_state_of_a_live_kernel():
    """Смысл подключения: пережить перезапуск редактора, не потеряв память ядра.

    Тяжёлые фреймы после долгого запроса стоят дороже самого редактора, а сейчас они
    умирали вместе с ним.
    """
    import io
    import os
    import time

    from conftest import Sink

    from jupyter_nvim.kernel import KernelSession
    from jupyter_nvim.router import Router
    from jupyter_nvim.rpc import Rpc

    first_sink = Sink()
    first = KernelSession(Rpc(stdin=io.StringIO(""), stdout=first_sink), Router(), poll=0.05)
    first.start(kernel_name="python3")
    first_sink.wait(is_ready, what="готовности первого")
    first.execute("a3f9", 1, "сокровище = 42")
    first_sink.wait(done_for("a3f9"), what="первой ячейки")

    connection, pid = first.connection_file(), first.kernel_pid()
    first._stop_pumps()  # редактор ушёл, а ядро осталось жить

    second_sink = Sink()
    second = KernelSession(Rpc(stdin=io.StringIO(""), stdout=second_sink), Router(), poll=0.05)
    try:
        info = second.attach(connection_file=connection, kernel_name="python3", pid=pid)
        assert info["attached"] is True
        second_sink.wait(is_ready, what="готовности после подключения")

        second.execute("b7e1", 1, "print(сокровище)")
        msgs = second_sink.wait(done_for("b7e1"), what="ячейки в подключённом ядре")

        assert stream_text(msgs, "b7e1") == "42", "состояние ядра должно пережить смену хозяина"
        (done,) = pick(msgs, Ev.EXEC_DONE, "b7e1")
        assert done["data"]["status"] == ExecStatus.OK
    finally:
        second.shutdown(deadline=1.0)

    # В жизни подключённое ядро — сирота, и убитого пожинает launchd. Здесь оно осталось
    # дитём pytest, поэтому после SIGKILL висит зомби, а os.kill(pid, 0) на зомби проходит.
    # Пожинаем через первую сессию: её poll() и снимет запись из таблицы процессов.
    try:
        first.shutdown(deadline=1.0)
    except Exception:
        pass

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError(f"подключённое ядро {pid} пережило гашение")


def test_attached_kernel_interrupts_by_signal():
    """interrupt_kernel для чужого ядра бросает RuntimeError — прерываем сигналом."""
    import io
    import os
    import time

    from conftest import Sink

    from jupyter_nvim.kernel import KernelSession
    from jupyter_nvim.router import Router
    from jupyter_nvim.rpc import Rpc

    owner_sink = Sink()
    owner = KernelSession(Rpc(stdin=io.StringIO(""), stdout=owner_sink), Router(), poll=0.05)
    owner.start(kernel_name="python3")
    owner_sink.wait(is_ready, what="готовности")
    connection, pid = owner.connection_file(), owner.kernel_pid()
    owner._stop_pumps()

    sink = Sink()
    guest = KernelSession(Rpc(stdin=io.StringIO(""), stdout=sink), Router(), poll=0.05)
    try:
        guest.attach(connection_file=connection, kernel_name="python3", pid=pid)
        sink.wait(is_ready, what="готовности после подключения")

        guest.execute("c001", 1, "import time\nwhile True:\n    time.sleep(0.05)")
        sink.wait(lambda ms: pick(ms, Ev.EXEC_STARTED, "c001"), what="начала ячейки")
        time.sleep(0.5)
        guest.interrupt()

        msgs = sink.wait(done_for("c001"), timeout=30, what="прерывания")
        (done,) = pick(msgs, Ev.EXEC_DONE, "c001")
        assert done["data"]["status"] == ExecStatus.ERROR
        (err,) = pick(msgs, Ev.EXEC_ERROR, "c001")
        assert err["data"]["ename"] == "KeyboardInterrupt", err["data"]
    finally:
        guest.shutdown(deadline=1.0)
        try:
            owner.shutdown(deadline=1.0)  # пожать зомби, см. соседний тест
        except Exception:
            pass


def _bar_module(live, **opts) -> str:
    """Какой класс достаётся ядру по `from tqdm.auto import tqdm` — так же, как коду пользователя."""
    session, sink, _ = live(**opts)
    session.execute(
        "a3f9",
        1,
        "import importlib.util as u\n"
        "if u.find_spec('tqdm') is None or u.find_spec('ipywidgets') is None:\n"
        "    print('нет')\n"
        "else:\n"
        "    from tqdm.auto import tqdm\n"
        # класс, собранный самим tqdm.auto, называет своим модулем себя же — что он такое
        # на самом деле, видно по первому предку
        "    name = tqdm.__module__\n"
        "    print(tqdm.__mro__[1].__module__ if name == 'tqdm.auto' else name)\n",
    )
    return stream_text(sink.wait(done_for("a3f9")), "a3f9")


def test_progress_bar_is_text_not_widget(live):
    """§6.6: виджетный бар мы не нарисуем, поэтому ядру подменяем его на текстовый."""
    module = _bar_module(live)

    if module == "нет":
        pytest.skip("в ядре нет tqdm или ipywidgets — подменять нечего")
    assert module == "tqdm.std", "тумблер включён: бар должен быть текстовым"


def test_text_progress_can_be_turned_off(live):
    """Выключенный тумблер ядро не трогает: бар остаётся тем, что выбрал сам tqdm."""
    module = _bar_module(live, text_progress=False)

    if module == "нет":
        pytest.skip("в ядре нет tqdm или ipywidgets — подменять нечего")
    assert module == "tqdm.notebook", "ядро с ipywidgets само выбирает виджетный бар"


def test_text_progress_reaches_an_already_imported_consumer(live):
    """Случай `kernel.attach`: пакет забрал бар себе до того, как мы пришли."""
    session, sink, _ = live()
    session.execute(
        "a3f9",
        1,
        "import sys, types\n"
        "import tqdm.auto\n"
        "widget_bar = getattr(tqdm.auto, 'notebook_tqdm')\n"
        "жилец = types.ModuleType('жилец')\n"
        "жилец.tqdm = widget_bar\n"
        "sys.modules['жилец'] = жилец\n"
        + TEXT_TQDM_SOURCE
        + "\nprint(sys.modules['жилец'].tqdm.__module__)\n",
    )

    module = stream_text(sink.wait(done_for("a3f9")), "a3f9")

    assert module == "tqdm.std", "чужая ссылка на виджетный бар тоже должна быть подменена"


def test_dataframe_keeps_its_html_repr_for_export(live):
    """HTML, который нарисовал бы Jupyter, лежит рядом с таблицей: по нему собирается экспорт."""
    session, sink, outdir = live()
    session.execute("a3f9", 1, "import polars as pl\npl.DataFrame({'a': [1, 2]})")
    sink.wait(done_for("a3f9"))

    rec = outdir.last("a3f9")
    assert rec["reprs"] == ["a3f9/1.repr.html"]
    assert "<table" in (outdir.base / rec["reprs"][0]).read_text(encoding="utf-8")
    assert "result_span" not in rec, "repr таблицы в текст не шёл — вырезать нечего"


def test_html_result_marks_where_its_text_is(live):
    """Объект с HTML без таблицы (report_style, Styler): его текст в .txt помечен для экспорта."""
    session, sink, outdir = live()
    session.execute("b1c2", 1, "from IPython.display import HTML\nprint('до')\nHTML('<b>жирно</b>')")
    sink.wait(done_for("b1c2"))

    rec = outdir.last("b1c2")
    text = (outdir.base / rec["text" if "text" in rec else "path"]).read_text(encoding="utf-8")
    start, end = rec["result_span"]
    assert text[start:end] == "<IPython.core.display.HTML object>"
    assert "<b>жирно</b>" in (outdir.base / rec["reprs"][0]).read_text(encoding="utf-8")


def test_cleared_output_drops_its_repr(live):
    session, sink, outdir = live()
    session.execute(
        "c3d4", 1,
        "from IPython.display import HTML, display, clear_output\n"
        "display(HTML('<i>кадр 1</i>'))\nclear_output(wait=True)\ndisplay(HTML('<i>кадр 2</i>'))",
    )
    sink.wait(done_for("c3d4"))

    rec = outdir.last("c3d4")
    assert len(rec["reprs"]) == 1
    assert "кадр 2" in (outdir.base / rec["reprs"][0]).read_text(encoding="utf-8")
