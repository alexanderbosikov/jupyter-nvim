"""Живое ядро: ZeroMQ-протокол Jupyter за фасадом. ARCHITECTURE.md §6.2, §4.2, §4.5.

Четыре свойства, определяющие устройство модуля:

1. Готовность определяется одним `kernel_info_request` со своим `msg_id` (§6.2). `wait_for_ready`
   не вызывается никогда: он сыплет запросами и дренирует iopub, унося вывод уже запущенных ячеек.
2. Регистрация в роутере происходит **до** отправки `execute_request`, поэтому сообщение не может
   приехать раньше своей записи. Для этого запрос собирается вручную — `msg_id` нужен заранее.
3. Прогон закрывается, когда пришли **и** `idle` с iopub, **и** `execute_reply` с shell: это разные
   каналы, порядок доставки не гарантирован, а статус ошибки живёт в реплае.
4. Готовность — это ответ на shell **и** живой iopub. iopub работает через PUB/SUB, подписка встаёт
   не мгновенно, и всё опубликованное до неё теряется безвозвратно. Проверено экспериментом: если
   объявить готовность по одному лишь `kernel_info_reply`, первая ячейка регулярно приезжает без
   вывода.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from queue import Empty
from typing import Any, Callable

from . import figures, frames, progress
from .mime import render as render_mime
from .outdir import RUNTIME_FILE
from .protocol import ErrCode, Ev, ExecStatus, KernelState
from .router import Exec, Router
from .rpc import Rpc, RpcError
from .stream import StreamBuffer, strip_ansi

RESULT_TYPES = {"execute_result", "display_data", "update_display_data"}

PROBE_CODE = "try:\n    input()\nexcept BaseException:\n    pass\n"
"""Скрытая ячейка для подтверждения маршрута stdin. См. `_settle_stdin`."""

GLOBAL_TYPES = {"status", "iopub_welcome"}
"""Сообщения без родителя по своей природе: не orphan, а служебный шум ядра."""

SILENT_TYPES = {"execute_input"}
"""Есть родитель, но показывать нечего: код ячейки Lua и так знает."""

SHELL_TIMEOUT = 10.0
"""Сколько ждём ответа на `kernel_info_request`, прежде чем сказать, что ядро молчит.

Отдельный и короткий предел именно у shell, потому что этот этап ни от чего не зависит:
отвечает главный цикл ядра, до всякого пользовательского кода. Измерено на 120 стартах
(оба kernelspec'а, в том числе по четыре ядра параллельно) — медиана 0.26–0.32 с, максимум
**0.43 с**, и параллельный запуск его не сдвинул. Десять секунд — двадцатикратный запас к
худшему наблюдённому и примерно двукратный к худшему полному старту (4.4 с на 400 прогонах).

Молчание ровно здесь — форма ipython/ipykernel#1529: ROUTER shell-канала перестаёт
перечитывать сокет, и ядро не отвечает никогда (влито 13.08.2026, в релиз 7.3.0 не попало).
"""

READY_TIMEOUT = 30.0
"""Сколько всего ядру позволено оставаться STARTING, когда на shell оно уже ответило.

Запас больше, чем у shell, потому что оставшиеся этапы честно дольше: подписка iopub и
особенно проба stdin с её повтором и `interrupt` (§6.2). Наблюдаемый максимум — 0.84 с.

Предел вообще нужен потому, что молчание ничем не ограничено само по себе: `_watchdog`
замечает только смерть процесса, а живое, но не отвечающее ядро остаётся STARTING навсегда —
и очередь запусков в Lua копится вечно, показывая «в очереди» и ничего больше.
"""


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс. Сигнал 0 ничего не делает, только проверяет право его послать."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _python_spec_manager(python: str) -> Any:
    """Менеджер kernelspec'ов, который на любое имя отдаёт ipykernel на `python`.

    Подменяется менеджер, а не `KernelManager._kernel_spec`: это публичный трейт, и
    `restart_kernel` берёт spec через него же — рестарт останется на том же интерпретаторе.
    """
    from jupyter_client.kernelspec import KernelSpec, KernelSpecManager

    spec = KernelSpec(
        argv=[python, "-m", "ipykernel_launcher", "-f", "{connection_file}"],
        display_name=f"Python ({python})",
        language="python",
    )

    class _Pinned(KernelSpecManager):
        def get_kernel_spec(self, kernel_name: str) -> KernelSpec:
            return spec

    return _Pinned()


class KernelSession:
    def __init__(
        self,
        rpc: Rpc,
        router: Router | None = None,
        *,
        outdir_for: Callable[[], Any] | None = None,
        poll: float = 0.1,
        history_limit: int = 5,
    ) -> None:
        self._rpc = rpc
        self._router = router or Router()
        self._outdir_for = outdir_for or (lambda: None)
        self._poll = poll
        self._history_limit = history_limit
        # сокет nvim-владельца: по нему агент снаружи находит, куда слать --remote-expr
        self._nvim_socket: str | None = None
        self._pending: dict[str, dict[str, Any]] = {}

        self._km: Any = None
        self._attached_pid: int | None = None  # не None — ядро чужое, подключённое
        self._text_progress = True  # см. §6.6: бар виджетом нам не показать
        self._retina = True  # см. figures.py: png для HiDPI
        self._released = False  # ядро отпущено жить дальше: след трогать нельзя
        self._launch_args: dict[str, Any] = {}
        self._client: Any = None
        self._pump_stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._streams: dict[tuple[str, str], StreamBuffer] = {}
        self._lock = threading.Lock()

        self._state = KernelState.NONE
        self._state_t0 = time.monotonic()
        self._shell_timeout = SHELL_TIMEOUT
        self._ready_timeout = READY_TIMEOUT
        self._stuck_reported = False
        self._info_msg_ids: set[str] = set()
        self._shell_ready = False
        self._iopub_live = False
        self._stdin_live = False
        self._probe_msg_ids: set[str] = set()
        # текущая проба stdin и три её вехи: началась (status busy), прислала input_request,
        # завершилась (execute_reply). См. _probe_stdin: без вех проба могла остаться висеть
        self._probe_current: str | None = None
        self._probe_busy = threading.Event()
        self._probe_seen = threading.Event()
        self._probe_replied = threading.Event()
        self._stdin_started = False
        self._ready_lock = threading.Lock()
        self._restarting = False
        self._banner: dict[str, Any] = {}
        self._kernel_log: Path | None = None
        self._kernel_log_fh: Any = None

    # ---------- состояние ----------

    @property
    def router(self) -> Router:
        return self._router

    def state(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "since_ms": int((time.monotonic() - self._state_t0) * 1000),
            **self._banner,
        }

    def _set_state(self, state: str, **data: Any) -> None:
        if state == self._state:
            return
        self._state = state
        self._state_t0 = time.monotonic()
        self._rpc.event(Ev.KERNEL_STATE, state=state, **data)

    # ---------- жизненный цикл ----------

    def start(
        self,
        kernel_name: str = "python3",
        cwd: str | None = None,
        env: dict | None = None,
        log_file: str | None = None,
        text_progress: bool = True,
        kernel_python: str | None = None,
        retina: bool = True,
    ) -> dict[str, Any]:
        """Поднять своё ядро.

        `kernel_python` — интерпретатор ядра напрямую, мимо kernelspec'ов: так ядро берётся из
        `.venv` проекта, а сайдкар остаётся в своём окружении (ARCHITECTURE.md §7.8).
        kernelspec, лежащий внутри проектного venv, отсюда не виден — `KernelSpecManager`
        ищет в окружении сайдкара, а `python3` и вовсе подменяет своим нативным.
        """
        from jupyter_client.manager import KernelManager

        if self._km is not None:
            raise RpcError(ErrCode.BAD_REQUEST, "ядро уже запущено; нужен kernel.restart")
        if kernel_python and not os.access(kernel_python, os.X_OK):
            raise RpcError(ErrCode.BAD_REQUEST, f"нет интерпретатора ядра {kernel_python}")

        self._set_state(KernelState.STARTING)
        if kernel_python:
            self._km = KernelManager(
                kernel_name=kernel_name, kernel_spec_manager=_python_spec_manager(kernel_python)
            )
        else:
            self._km = KernelManager(kernel_name=kernel_name)
        self._attached_pid = None
        self._released = False
        self._text_progress = text_progress
        self._retina = retina
        self._launch_args = {
            "kernel_name": kernel_name,
            "kernel_python": kernel_python,
            "cwd": cwd,
            "env": env,
            "log_file": log_file,
            "text_progress": text_progress,
            "retina": retina,
        }
        launch = {
            "env": self._launch_env(env, kernel_python),
            "stderr": self._open_kernel_log(log_file),
        }
        if cwd:
            launch["cwd"] = cwd
        self._km.start_kernel(**launch)
        self._open_client()

        self._write_runtime(kernel_name, kernel_python)

        return {
            "kernel_id": os.path.basename(self._km.connection_file),
            "connection_file": self._km.connection_file,
            "kernel_name": kernel_name,
            "kernel_python": kernel_python,
            "kernel_log": str(self._kernel_log),
            "attached": False,
        }

    def attach(
        self,
        connection_file: str,
        kernel_name: str = "python3",
        pid: int | None = None,
        cwd: str | None = None,
        env: dict | None = None,
        log_file: str | None = None,
        text_progress: bool = True,
        kernel_python: str | None = None,
        retina: bool = True,
    ) -> dict[str, Any]:
        """Подключиться к уже живущему ядру по его connection-файлу.

        Смысл — пережить перезапуск редактора, не теряя состояния: тяжёлые фреймы после
        долгого запроса остаются в памяти ядра. Обмен сообщениями с чужим процессом
        работает как со своим, а вот управление им — нет: `KernelManager` без провизионера
        отвечает `is_alive() == False`, `interrupt_kernel` бросает RuntimeError, а
        `shutdown_kernel` — AssertionError, оставляя ядро живым. Проверено на
        jupyter_client 8.9.1, поэтому всё управление подключённым ядром идёт через pid.

        Аргументы запуска запоминаются: рестарт подключённого ядра — это погасить чужое и
        поднять своё, иначе перезапускать было бы нечем.
        """
        from jupyter_client.manager import KernelManager

        if self._km is not None:
            raise RpcError(ErrCode.BAD_REQUEST, "ядро уже запущено; нужен kernel.shutdown")
        if pid is not None and not _pid_alive(int(pid)):
            raise RpcError(ErrCode.BAD_REQUEST, f"ядра с pid {pid} нет в живых")
        if not os.path.exists(connection_file):
            raise RpcError(ErrCode.BAD_REQUEST, f"нет connection-файла {connection_file}")

        self._set_state(KernelState.STARTING)
        km = KernelManager(kernel_name=kernel_name)
        km.load_connection_file(connection_file)
        self._km = km
        self._attached_pid = int(pid) if pid else None
        self._text_progress = text_progress
        self._retina = retina
        self._launch_args = {
            "kernel_name": kernel_name,
            "kernel_python": kernel_python,
            "cwd": cwd,
            "env": env,
            "log_file": log_file,
            "text_progress": text_progress,
            "retina": retina,
        }
        self._open_client()
        self._write_runtime(kernel_name, kernel_python)

        return {
            "kernel_id": os.path.basename(connection_file),
            "connection_file": connection_file,
            "kernel_name": kernel_name,
            "kernel_log": str(self._kernel_log) if self._kernel_log else "",
            "attached": True,
        }

    def release(self) -> dict[str, Any]:
        """Отпустить ядро: закрыть свои каналы и забыть о нём, не гася.

        Нужно, чтобы редактор мог выйти, оставив ядро жить, — иначе подключение к живому
        ядру спасало бы только от аварии, а не от обычного `:qa`. След на диске при этом
        сохраняется намеренно: наш pid скоро станет мёртвым, и запись сама превратится в
        то, что ищет `jupyter.orphans` — живое ядро без хозяина, к которому можно
        подключиться.
        """
        if self._km is None:
            return {"released": False}
        pid = self.kernel_pid() or self._attached_pid
        # Файл соединения переживает нас вместе с ядром. Без этой строчки отпущенное ядро
        # становится недостижимым: KernelManager.__del__ зовёт cleanup_connection_file,
        # процесс остаётся жить, а подключиться к нему уже нечем.
        try:
            self._km._connection_file_written = False
        except Exception:  # приватное поле: версия могла его переименовать
            self._rpc.log("warn", "не удалось сохранить connection-файл отпущенного ядра")
        self._stop_pumps()
        for ex in self._router.abort_all():
            self._emit_done(ex)
        if self._kernel_log_fh is not None:
            self._kernel_log_fh.close()
            self._kernel_log_fh = None
        self._released = True
        self._km = None
        self._attached_pid = None
        self._client = None
        self._set_state(KernelState.NONE)
        return {"released": True, "kernel_pid": pid}

    def _alive(self) -> bool:
        """Живо ли ядро.

        У подключённого чужого процесса спрашивать некого: менеджер без провизионера
        всегда отвечает «нет», и сторож немедленно объявил бы ядро мёртвым.
        """
        if self._km is None:
            return False
        if self._attached_pid is not None:
            return _pid_alive(self._attached_pid)
        return self._km.is_alive()

    def _interrupt_kernel(self) -> None:
        """Прервать выполнение. Чужому процессу — сигналом: менеджер этого не умеет."""
        if self._attached_pid is not None:
            os.kill(self._attached_pid, signal.SIGINT)
        else:
            self._km.interrupt_kernel()

    def _launch_env(self, env: dict | None, kernel_python: str | None = None) -> dict[str, str]:
        """Окружение ядра: bin его интерпретатора впереди PATH.

        kernelspec может задавать интерпретатор относительно — у venv'ного `python3` в argv
        стоит просто "python". Тогда ядро берётся из PATH, а он у nvim, запущенного из GUI,
        произвольный: в чистом PATH бинарника `python` может не быть вообще, и ячейка падает
        с ModuleNotFoundError на первом же импорте. Мы уже знаем нужный интерпретатор — тот,
        которым запущен сам сайдкар, — поэтому кладём его каталог первым. Абсолютные argv
        в kernelspec это никак не затрагивает.

        Ядро из проектного venv (`kernel_python`) получает впереди свой bin, а не наш:
        `!python`, `subprocess` и `uv` из ячейки должны видеть окружение проекта.
        """
        merged = {**os.environ, **(env or {})}
        bin_dir = os.path.dirname(kernel_python or sys.executable)
        merged["PATH"] = os.pathsep.join([bin_dir, merged.get("PATH", "")]).rstrip(os.pathsep)
        return merged

    def _open_kernel_log(self, log_file: str | None) -> Any:
        """Свой файл для stderr ядра — не наследовать наш.

        ipykernel пишет туда собственные логи, включая безобидный баннер про TCP без
        шифрования на каждом старте. Унаследованный stderr означал бы, что этот баннер
        доезжает до пользователя как ошибка сайдкара, а настоящие падения тонут в шуме.
        Наш stderr остаётся только под наши трейсбеки.
        """
        self._kernel_log = Path(
            log_file or os.path.join(tempfile.gettempdir(), f"jupyter-nvim-kernel-{os.getpid()}.log")
        )
        self._kernel_log.parent.mkdir(parents=True, exist_ok=True)
        self._kernel_log_fh = self._kernel_log.open("ab")
        return self._kernel_log_fh

    def _open_client(self) -> None:
        self._client = self._km.client()
        self._client.start_channels()
        self._pump_stop = threading.Event()
        self._threads = []
        for name, getter in (
            ("iopub", self._client.get_iopub_msg),
            ("shell", self._client.get_shell_msg),
            ("stdin", self._client.get_stdin_msg),
        ):
            self._spawn(f"jn-{name}", self._pump, name, getter, self._pump_stop)
        self._spawn("jn-watchdog", self._watchdog, self._pump_stop)
        self._probe_ready()

    def _spawn(self, name: str, fn: Callable, *args: Any) -> None:
        t = threading.Thread(target=fn, args=args, daemon=True, name=name)
        t.start()
        self._threads.append(t)

    def _probe_ready(self) -> None:
        """§6.2: готовность = ответ на shell И живой iopub. `wait_for_ready` не вызывается никогда."""
        self._shell_ready = False
        self._iopub_live = False
        self._stdin_live = False
        self._stuck_reported = False  # рестарт — это новый отсчёт, а не продолжение старого
        self._info_msg_ids = set()
        self._probe_msg_ids = set()
        self._probe_current = None
        self._stdin_started = False
        self._set_state(KernelState.STARTING)
        self._send_kernel_info()
        self._spawn("jn-ready", self._ready_prober, self._pump_stop)

    def _send_hidden(self, code: str, allow_stdin: bool = False, as_probe: bool = False) -> str:
        """Скрытая ячейка: в историю не попадает, наверх её сообщения не уходят.

        `as_probe` помечает её текущей пробой stdin ДО отправки: `status: busy` на неё
        приходит в потоке iopub и может обогнать возврат из `send()` — тогда `_probe_busy`
        не поставится и проба зря объявит себя `stuck`.
        """
        content = {
            "code": code,
            "silent": True,
            "store_history": False,
            "user_expressions": {},
            "allow_stdin": allow_stdin,
            "stop_on_error": False,
        }
        with self._lock:
            msg = self._client.session.msg("execute_request", content)
            msg_id = msg["header"]["msg_id"]
            self._probe_msg_ids.add(msg_id)
            if as_probe:
                self._probe_current = msg_id
            self._client.shell_channel.send(msg)
        return msg_id

    def _send_kernel_info(self) -> None:
        """Под общим замком: сокет shell один и не потокобезопасен, а `_ready_prober`
        шлёт сюда из своего потока одновременно со скрытыми ячейками старта.
        """
        with self._lock:
            msg = self._client.session.msg("kernel_info_request", {})
            self._info_msg_ids.add(msg["header"]["msg_id"])
            self._client.shell_channel.send(msg)

    def _ready_prober(self, stop: threading.Event) -> None:
        """Пока iopub молчит, переспрашиваем kernel_info: его status-пара и докажет, что подписка жива.

        В отличие от `wait_for_ready`, здесь (а) iopub не дренируется, (б) цикл кончается на
        первом же полученном сообщении, (в) лишние status'ы отсекаются роутером по чужому родителю.
        """
        for _ in range(60):
            if stop.wait(0.15) or self._iopub_live or self._km is None:
                return
            try:
                self._send_kernel_info()
            except Exception:
                return

    def _settle_stdin(self, stop: threading.Event) -> None:
        """Подтвердить маршрут stdin настоящим `input()`, а не сном.

        ROUTER ядра узнаёт нашу identity только после того, как DEALER подключился, а посланный до
        этого `input_request` теряется молча — измеренное окно 50–300 мс и зависит от нагрузки.
        Пустой `input_reply` заранее посылать нельзя: если он придёт в зазор между запросом и
        ожиданием ответа, ядро примет его за ответ пользователя и `input()` вернёт пустую строку.

        Поэтому — самопроверка: скрытая ячейка вызывает `input()`, мы отвечаем на её запрос.
        Пришёл запрос — маршрут есть. Не пришёл — ядро висит в ожидании, снимаем `interrupt`
        (его глотает `except BaseException`) и пробуем снова.

        Каждая проба доводится до её `execute_reply` (см. `_probe_stdin`): раньше цикл слал
        следующую пробу, не дождавшись конца предыдущей, и ядро можно было оставить висящим
        в `input()` навсегда — с виду `ready`, а на `execute` тишина.
        """
        for _ in range(5):
            if stop.is_set() or self._km is None:
                return
            outcome = self._probe_stdin(stop)
            if outcome != "seen":
                self._rpc.log("debug", f"проба stdin: {outcome}")
            if outcome == "seen":
                self._stdin_live = True
                self._maybe_ready()
                return
            if outcome == "stuck":
                break  # ядро не отвечает даже на interrupt: дальнейшие пробы только добавят очереди
        self._rpc.log("warn", "маршрут stdin не подтверждён: input() в ячейке может не сработать")
        self._stdin_live = True
        self._maybe_ready()

    def _wait_event(self, event: threading.Event, timeout: float, stop: threading.Event) -> bool:
        """Ждать веху, не пропуская сигнал остановки: иначе гашение ядра ждало бы наш таймаут."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if event.wait(0.05):
                return True
            if stop.is_set():
                return False
        return False

    def _probe_stdin(self, stop: threading.Event) -> str:
        """Одна проба маршрута stdin. Возвращает `seen`, `lost` или `stuck`.

        Инвариант: проба заканчивается только вместе со своим `execute_reply`, то есть после
        неё ядро снова свободно. Два следствия, оба выстраданные:

        - `interrupt` уходит только когда проба уже выполняется (`status: busy` с её parent).
          Раньше он мог уйти, пока ядро ещё занято предыдущей ячейкой — а вне выполнения
          ipykernel держит SIGINT в SIG_IGN, и такой interrupt просто пропадал. Тогда каждый
          следующий interrupt освобождал предыдущую пробу, а последняя оставалась висеть в
          `input()`; все `execute` вставали за ней в очередь, ядро молчало при состоянии ready.
          Воспроизводилось примерно на одном старте из пятнадцати;
        - ответ на `input_request` уходит сразу из `_on_stdin`, и после него ячейка завершается
          сама — reply всё равно дожидаемся, чтобы READY не наступал посреди чужой ячейки.
        """
        self._probe_busy.clear()
        self._probe_seen.clear()
        self._probe_replied.clear()
        self._send_hidden(PROBE_CODE, allow_stdin=True, as_probe=True)  # метка ставится внутри, до отправки

        # до начала выполнения ядро может быть занято помощником из §7.1 — его прерывать нельзя
        if not self._wait_event(self._probe_busy, 10.0, stop):
            return "stuck"
        if self._wait_event(self._probe_seen, 0.4, stop):
            self._wait_event(self._probe_replied, 5.0, stop)
            return "seen"

        # input_request не дошёл: ядро висит в input(). Снимаем interrupt, пока не придёт reply
        for _ in range(5):
            if stop.is_set() or self._km is None:
                return "stuck"
            if self._probe_seen.is_set():  # запрос всё же дошёл, просто позже окна
                self._wait_event(self._probe_replied, 5.0, stop)
                return "seen"
            try:
                if not self._alive():
                    return "stuck"
                self._interrupt_kernel()
            except Exception:
                return "stuck"
            if self._wait_event(self._probe_replied, 0.5, stop):
                return "seen" if self._probe_seen.is_set() else "lost"
        return "stuck"

    def _maybe_ready(self) -> None:
        """Этапы готовности строго последовательны, и порядок здесь не косметический.

        Проба stdin умеет снимать `interrupt`, а SIGINT, прилетевший в ядро, которое ещё импортирует
        модули, обрывает его собственный старт (наблюдалось под нагрузкой). Поэтому сначала ядро
        должно доказать, что его главный цикл жив — ответом на shell и живым iopub, — и только потом
        мы имеем право что-то ему прерывать. Внедрение помощника из §7.1 по той же причине едет здесь.
        """
        if not (self._shell_ready and self._iopub_live):
            return

        with self._ready_lock:
            begin_settle = not self._stdin_started
            self._stdin_started = True

        if begin_settle:
            self._send_hidden(frames.HELPER_SOURCE)
            if self._text_progress:
                # до первой ячейки пользователя: `from tqdm.auto import tqdm` в его коде
                # заберёт уже подменённый бар, а не виджетный (§6.6)
                self._send_hidden(progress.TEXT_TQDM_SOURCE)
            if self._retina:
                # тоже до первой ячейки: конфиг читается, когда первый график создаёт бэкенд
                self._send_hidden(figures.RETINA_SOURCE)
            self._spawn("jn-stdin-settle", self._settle_stdin, self._pump_stop)
            return

        # и из STUCK тоже: молчание могло кончиться само, и заставлять человека
        # перезапускать живое ответившее ядро незачем
        if self._stdin_live and self._state in (KernelState.STARTING, KernelState.STUCK):
            self._set_state(KernelState.READY, **self._banner)

    def restart(self) -> dict[str, Any]:
        self._require_km()
        if self._attached_pid is not None:
            # чужое ядро перезапускать нечем: провизионера нет, спавнить его мы не можем.
            # Гасим и поднимаем своё — снаружи это ровно то, чего ждут от «перезапустить».
            args = dict(self._launch_args)
            aborted = self._router.abort_all()
            self.shutdown(deadline=1.0)
            started = self.start(**args)
            for ex in aborted:
                self._emit_done(ex)
            return {"kernel_id": started["kernel_id"], "aborted": len(aborted)}
        self._restarting = True
        try:
            self._stop_pumps()
            aborted = self._router.abort_all()
            self._km.restart_kernel(now=False)
            self._streams.clear()
            # клиент пересоздаётся целиком: иначе очередь сокета переживает рестарт
            self._open_client()
        finally:
            self._restarting = False
        for ex in aborted:
            self._emit_done(ex)
        return {"kernel_id": os.path.basename(self._km.connection_file), "aborted": len(aborted)}

    def interrupt(self) -> dict[str, Any]:
        self._require_km()
        self._interrupt_kernel()
        return {"active": len(self._router)}

    def kernel_pid(self) -> int | None:
        """pid процесса ядра. Путь к нему зависит от версии jupyter_client — идём осторожно."""
        km = self._km
        if km is None:
            return None
        for owner in (getattr(km, "provisioner", None), km):
            proc = getattr(owner, "process", None) or getattr(owner, "kernel", None)
            pid = getattr(proc, "pid", None)
            if pid:
                return int(pid)
        return None

    def connection_file(self) -> str | None:
        return self._km.connection_file if self._km is not None else None

    def _write_runtime(self, kernel_name: str, kernel_python: str | None = None) -> None:
        """Оставить след: кто держит ядро и какой у него pid.

        Нужно, чтобы осиротевшее ядро можно было опознать. nvim не ждёт нашего
        завершения — иначе выход из редактора стоил бы полторы секунды, — а мы можем
        не дожить до гашения: SIGKILL, падение интерпретатора, что угодно. Тогда ядро
        останется жить, и заметить это можно только по записи: сайдкара нет, а pid
        ядра ещё отвечает.
        """
        outdir = self._outdir_for()
        if outdir is None:
            return
        record = {
            "sidecar_pid": os.getpid(),
            # питон с polars: им `jn show` и превью читают parquet, сами они — только stdlib
            "sidecar_python": sys.executable,
            "owner_pid": os.getppid(),  # nvim
            "socket": self._nvim_socket,
            "kernel_pid": self.kernel_pid(),
            "kernel_name": kernel_name,
            "kernel_python": kernel_python,
            # по нему ядро опознаётся в списке процессов: путь уникален и стоит в его argv
            "connection_file": self._km.connection_file,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        try:
            path = outdir.base / RUNTIME_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            self._rpc.log("warn", f"не удалось записать {RUNTIME_FILE}: {e}")

    def _clear_runtime(self) -> None:
        outdir = self._outdir_for()
        if outdir is None:
            return
        try:
            (outdir.base / RUNTIME_FILE).unlink(missing_ok=True)
        except OSError:
            pass

    def shutdown(self, deadline: float | None = None) -> dict[str, Any]:
        """Погасить ядро. `deadline` — сколько секунд ждать вежливого выхода.

        jupyter_client шлёт SIGTERM на половине этого срока и SIGKILL в конце, так что
        малый deadline — это гарантия, что ядро умрёт быстро. Дефолт (5 с) оставлен для
        явного `kernel.shutdown` от пользователя: там незачем торопиться.
        """
        if self._km is None:
            if not self._released:
                self._clear_runtime()
            return {}
        self._stop_pumps()
        for ex in self._router.abort_all():
            self._emit_done(ex)
        try:
            # мёртвое ядро гасить нечем: shutdown_request уйдёт в никуда, а jupyter_client
            # будет ждать его shutdown_wait_time (5 с) впустую
            if self._alive():
                if self._attached_pid is not None:
                    self._shutdown_attached(deadline or 5.0)
                else:
                    if deadline is not None:
                        self._km.shutdown_wait_time = deadline
                    self._km.shutdown_kernel(now=False)
        except Exception as e:
            self._rpc.log("warn", f"гашение ядра: {type(e).__name__}: {e}")
        finally:
            self._clear_runtime()
            if self._attached_pid is None:
                # connection-файл наш, его и убираем; чужой трогаем только если ядро умерло
                self._km.cleanup_resources()
            elif not _pid_alive(self._attached_pid):
                self._km.cleanup_resources()
            if self._kernel_log_fh is not None:
                self._kernel_log_fh.close()
                self._kernel_log_fh = None
            self._km = None
            self._attached_pid = None
            self._launch_args = {}
            self._client = None
            self._set_state(KernelState.NONE)
        return {}

    def _shutdown_attached(self, deadline: float) -> None:
        """Погасить чужое ядро: вежливо, потом сигналами.

        `shutdown_kernel` для подключённого ядра бросает AssertionError и оставляет его
        живым (jupyter_client 8.9.1), поэтому повторяем его лестницу вручную: просьба по
        протоколу, затем SIGTERM на половине срока, затем SIGKILL.
        """
        pid = self._attached_pid
        try:
            if self._client is not None:
                self._client.shutdown()
        except Exception as e:
            self._rpc.log("warn", f"просьба погаснуть не дошла: {type(e).__name__}: {e}")
        if pid is None:
            return
        for sig in (None, signal.SIGTERM, signal.SIGKILL):
            if sig is not None:
                try:
                    os.kill(pid, sig)
                except OSError:
                    return
            waited = 0.0
            while waited < deadline / 2:
                if not _pid_alive(pid):
                    return
                time.sleep(0.05)
                waited += 0.05

    def _stop_pumps(self) -> None:
        self._pump_stop.set()
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads = []
        if self._client is not None:
            try:
                self._client.stop_channels()
            except Exception:
                pass

    def _require_km(self) -> None:
        if self._km is None:
            raise RpcError(ErrCode.KERNEL_DEAD, "ядро не запущено")

    # ---------- выполнение ----------

    def execute(
        self,
        cell_id: str,
        run_id: int,
        code: str,
        result_expr: str = frames.CELL_RESULT,
        user_expressions: dict | None = None,
    ) -> dict[str, Any]:
        self._require_km()
        if self._state not in (KernelState.READY, KernelState.BUSY):
            raise RpcError(
                ErrCode.KERNEL_NOT_READY,
                f"ядро в состоянии {self._state}: запрос не отправлен",
                state=self._state,
            )

        exprs = dict(user_expressions or {})
        table_path = None
        outdir = self._outdir_for()
        if outdir is not None and result_expr:
            table_path = outdir.path_for(cell_id, run_id, "parquet")
            exprs["__jn"] = frames.dump_call(result_expr, table_path)

        content = {
            "code": code,
            "silent": False,
            "store_history": True,
            "user_expressions": exprs,
            "allow_stdin": True,
            "stop_on_error": True,
        }
        with self._lock:
            msg = self._client.session.msg("execute_request", content)
            msg_id = msg["header"]["msg_id"]
            ex = self._router.start(msg_id, cell_id, run_id)  # регистрация ДО отправки
            ex.code_sha = hashlib.sha256(code.encode()).hexdigest()[:8]
            self._pending[msg_id] = {"table_path": str(table_path) if table_path else None}
            self._client.shell_channel.send(msg)
        return {"msg_id": msg_id}

    def stdin_reply(self, value: str) -> dict[str, Any]:
        self._require_km()
        self._client.input(value)
        return {}

    # ---------- каналы ----------

    def _pump(self, name: str, getter: Callable, stop: threading.Event) -> None:
        handler = {"iopub": self._on_iopub, "shell": self._on_shell, "stdin": self._on_stdin}[name]
        while not stop.is_set():
            try:
                msg = getter(timeout=self._poll)
            except Empty:
                continue
            except Exception as e:
                if not stop.is_set():
                    self._rpc.log("error", f"канал {name} оборвался: {type(e).__name__}: {e}")
                return
            try:
                handler(msg)
            except Exception as e:  # один плохой месседж не должен убивать канал
                self._rpc.log("error", f"{name}: {type(e).__name__}: {e}", msg_type=msg.get("msg_type"))

    def _check_ready_deadline(self) -> bool:
        """Сказать вслух, что ядро молчит дольше отведённого. Возвращает, сказали ли сейчас.

        Отдельным методом, а не строкой в цикле: единственное, что тут интересно проверить, —
        когда именно мы объявляем молчание, а поднимать ради этого настоящий поток значит
        проверять таймеры вместо решения.
        """
        if self._state != KernelState.STARTING or self._stuck_reported:
            return False

        waited = time.monotonic() - self._state_t0
        if not self._shell_ready:
            if waited <= self._shell_timeout:
                return False
            reason = f"ядро не ответило на shell за {waited:.0f} с: процесс жив, но молчит"
        else:
            if waited <= self._ready_timeout:
                return False
            # shell ответил, значит главный цикл жив, а встало что-то одно из двух. Какое
            # именно — единственное, что тут можно сказать полезного: у подписки iopub и у
            # маршрута stdin разные причины и разные места, где смотреть
            stalled = "подписка iopub" if not self._iopub_live else "маршрут stdin"
            reason = f"ядро ответило на shell, но {stalled} молчит уже {waited:.0f} с"

        self._stuck_reported = True
        self._set_state(KernelState.STUCK, reason=reason)
        return True

    def _watchdog(self, stop: threading.Event) -> None:
        while not stop.wait(0.25):
            if self._restarting or self._km is None:
                continue
            self._check_ready_deadline()
            try:
                alive = self._alive()
            except Exception:
                alive = False
            if not alive:
                self._on_death()
                return

    def _on_death(self) -> None:
        aborted = self._router.abort_all()
        self._set_state(KernelState.DEAD, reason="процесс ядра завершился")
        for ex in aborted:
            self._emit_done(ex)

    # ---------- обработка сообщений ----------

    def _on_iopub(self, msg: dict) -> None:
        if not self._iopub_live:
            self._iopub_live = True  # подписка жива: с этого момента вывод не теряется
            self._maybe_ready()

        mtype = msg["msg_type"]
        parent = (msg.get("parent_header") or {}).get("msg_id")
        content = msg.get("content") or {}

        # проба stdin началась выполняться: только с этого момента её можно прерывать
        if parent is not None and parent == self._probe_current and mtype == "status":
            if content.get("execution_state") == "busy":
                self._probe_busy.set()

        res = self._router.resolve(parent)

        if res.exec is None:
            self._on_unowned(mtype, parent, content)
            return

        ex, late = res.exec, res.origin == "finished"

        if mtype == "status":
            phase = content.get("execution_state")
            if late:
                return
            if phase == "busy":
                self._set_state(KernelState.BUSY)
                # именно здесь запрос перестаёт быть очередью и становится работой
                ex.begin()
                self._emit(Ev.EXEC_STARTED, ex, False, msg_id=ex.msg_id, started_at=ex.started_at)
            elif phase == "idle":
                ex.saw_idle = True
                self._maybe_close(ex)
            return

        if mtype == "stream":
            name = content.get("name", "stdout")
            buf = self._streams.setdefault((ex.msg_id, name), StreamBuffer())
            ops = buf.feed(content.get("text", ""))
            if ops:
                self._emit(Ev.STREAM, ex, late, name=name, ops=[o.as_dict() for o in ops])
            return

        if mtype == "error":
            traceback = [strip_ansi(line) for line in content.get("traceback") or []]
            if not late:
                pending = self._pending.setdefault(ex.msg_id, {})
                pending["ename"] = content.get("ename")
                pending["traceback"] = traceback
            self._emit(
                Ev.EXEC_ERROR,
                ex,
                late,
                ename=content.get("ename"),
                evalue=content.get("evalue"),
                traceback=traceback,
            )
            return

        if mtype in RESULT_TYPES:
            payload = render_mime(
                content.get("data") or {},
                outdir=self._outdir_for(),
                cell_id=ex.cell_id,
                run_id=ex.run_id,
            )
            if not late:
                pending = self._pending.setdefault(ex.msg_id, {})
                # картинок и html за прогон бывает несколько — копим все, по порядку
                if payload.get("kind") == "image" and payload.get("path"):
                    pending.setdefault("images", []).append(payload["path"])
                elif payload.get("kind") == "html" and payload.get("path"):
                    pending.setdefault("html", []).append(payload["path"])
                elif payload.get("kind") in ("text", "html") and payload.get("text"):
                    pending["result_text"] = payload["text"]
                    pending["result_has_repr"] = bool(payload.get("repr_html"))
                if payload.get("repr_html"):
                    pending.setdefault("reprs", []).append(payload["repr_html"])
            ev = Ev.RESULT if mtype == "execute_result" else Ev.DISPLAY
            self._emit(ev, ex, late, **payload)
            return

        if mtype == "clear_output":
            self._streams.pop((ex.msg_id, "stdout"), None)
            self._streams.pop((ex.msg_id, "stderr"), None)
            pending = self._pending.get(ex.msg_id)
            if pending is not None and not late:
                # анимация (`clear_output(wait=True); display(fig)` в цикле): стёртые кадры —
                # не выводы прогона. Файлы удаляются при закрытии прогона, не сейчас: окно
                # вывода до следующего кадра ещё может их перечитать
                superseded = pending.setdefault("superseded", [])
                superseded += pending.pop("images", []) + pending.pop("html", []) + pending.pop("reprs", [])
                pending.pop("result_text", None)
                pending.pop("result_has_repr", None)
            self._emit(Ev.CLEAR_OUTPUT, ex, late, wait=content.get("wait", False))
            return

        if mtype in SILENT_TYPES:
            return

        self._rpc.log("debug", f"iopub без обработчика: {mtype}", cell_id=ex.cell_id)

    def _on_unowned(self, mtype: str, parent: str | None, content: dict) -> None:
        """Сообщение, не принадлежащее ни одному прогону.

        Разделение важное: `orphan` — это сообщение с *известным полем* parent, которого мы не знаем,
        то есть настоящая аномалия маршрутизации. А `parent_msg_id: null` — обычный вывод самого
        ядра (баннеры и предупреждения на старте), и его надо показать, а не считать сбоем.
        """
        if mtype in GLOBAL_TYPES or parent in self._probe_msg_ids:
            return

        if parent is None:
            if mtype == "stream":
                text = (content.get("text") or "").rstrip("\n")
                if text:
                    self._rpc.log("kernel", text, name=content.get("name", "stdout"))
            else:
                self._rpc.log("debug", f"iopub без родителя: {mtype}")
            return

        self._rpc.event(Ev.ORPHAN, parent_msg_id=parent, msg_type=mtype)

    def _on_shell(self, msg: dict) -> None:
        mtype = msg["msg_type"]
        parent = (msg.get("parent_header") or {}).get("msg_id")
        content = msg.get("content") or {}

        if mtype == "kernel_info_reply":
            if parent in self._info_msg_ids:
                impl = content.get("language_info") or {}
                self._banner = {
                    "implementation": content.get("implementation"),
                    "language": impl.get("name"),
                    "language_version": impl.get("version"),
                    "protocol_version": content.get("protocol_version"),
                }
                self._shell_ready = True
                self._maybe_ready()
            return

        if mtype == "execute_reply":
            if parent is not None and parent == self._probe_current:
                self._probe_replied.set()  # проба закончилась, ядро свободно
                return
            res = self._router.resolve(parent)
            if res.exec is None:
                return
            ex = res.exec
            ex.reply_status = content.get("status")
            ex.execution_count = content.get("execution_count")
            ex.user_expressions = content.get("user_expressions") or {}
            ex.saw_reply = True
            if res.origin == "active":
                self._maybe_close(ex)
            return

    def _on_stdin(self, msg: dict) -> None:
        if msg["msg_type"] != "input_request":
            return
        content = msg.get("content") or {}
        parent = (msg.get("parent_header") or {}).get("msg_id")

        if parent in self._probe_msg_ids:  # это наша проба маршрута, наверх не показываем
            self._probe_seen.set()
            self._client.input("")
            return

        res = self._router.resolve(parent)
        ex = res.exec
        self._rpc.event(
            Ev.INPUT_REQUEST,
            cell_id=ex.cell_id if ex else None,
            run_id=ex.run_id if ex else None,
            prompt=content.get("prompt", ""),
            password=content.get("password", False),
        )

    # ---------- закрытие прогона ----------

    def _maybe_close(self, ex: Exec) -> None:
        """Закрываем, когда пришли оба конца. `aborted` закрывает сразу: своего idle он не получит."""
        aborted = ex.saw_reply and ex.reply_status == "aborted"
        if not aborted and not (ex.saw_idle and ex.saw_reply):
            return
        status = {
            "ok": ExecStatus.OK,
            "error": ExecStatus.ERROR,
            "aborted": ExecStatus.ABORTED,
        }.get(ex.reply_status or "ok", ExecStatus.OK)
        closed = self._router.finish(ex.msg_id, status)
        if closed is None:
            return

        stdout = self._streams.pop((ex.msg_id, "stdout"), None)
        stderr = self._streams.pop((ex.msg_id, "stderr"), None)
        pending = self._pending.pop(ex.msg_id, {})
        for path in pending.get("superseded") or []:
            Path(path).unlink(missing_ok=True)

        table = frames.parse_dump((closed.user_expressions or {}).get("__jn"))
        if table and pending.get("table_path"):
            self._emit(Ev.RESULT, closed, False, kind="table", path=pending["table_path"], **table)

        self._persist(closed, pending, table, stdout, stderr)
        self._emit_done(closed)
        if not len(self._router) and self._state == KernelState.BUSY:
            self._set_state(KernelState.READY)

    def _persist(
        self,
        ex: Exec,
        pending: dict[str, Any],
        table: dict[str, Any] | None,
        stdout: StreamBuffer | None,
        stderr: StreamBuffer | None,
    ) -> None:
        """Запись прогона в `.jupyter-out/`. Пути в индексе — относительные (§7), в событиях — полные.

        Выводов за прогон бывает несколько — «посчитал, напечатал, нарисовал» — и все они
        попадают в `outputs` группами: весь текст одним файлом, потом картинки по порядку,
        потом html, потом таблица. `kind`/`path` остаются главным выводом (таблица, иначе
        первая картинка, иначе текст) — так их читали до `outputs`, и так читают сейчас
        `jupyter out --path` и снимок для агента.
        """
        outdir = self._outdir_for()
        if outdir is None:
            return

        record: dict[str, Any] = {
            "cell_id": ex.cell_id,
            "run_id": ex.run_id,
            "started_at": ex.started_at,
            "duration_ms": ex.duration_ms,
            "status": ex.status,
            "code_sha": ex.code_sha,
            "execution_count": ex.execution_count,
            "kind": "none",
            "path": None,
            "ename": pending.get("ename"),
        }

        has_table = bool(table and pending.get("table_path"))
        outputs: list[dict[str, Any]] = []

        result = "" if has_table else pending.get("result_text", "")
        parts = [
            p
            for p in (
                stdout.text().rstrip("\n") if stdout else "",
                stderr.text().rstrip("\n") if stderr else "",
                # repr датафрейма, который лёг таблицей, — дубль: таблица и так будет
                result,
                "\n".join(pending.get("traceback") or []),
            )
            if p
        ]
        blob = "\n".join(parts)
        if result and pending.get("result_has_repr"):
            # где в текстовом файле repr результата: экспорт вырезает его и ставит HTML
            before = parts[: [p is result for p in parts].index(True)]
            start = sum(len(p) + 1 for p in before)
            record["result_span"] = [start, start + len(result)]
        reprs = [self._rel(outdir, p) for p in pending.get("reprs") or []]
        if reprs:
            record["reprs"] = reprs
        if blob:
            path = outdir.path_for(ex.cell_id, ex.run_id, "txt")
            path.write_text(blob + "\n", encoding="utf-8")
            outputs.append({"kind": "text", "path": self._rel(outdir, path)})
        for path in pending.get("images") or []:
            outputs.append({"kind": "image", "path": self._rel(outdir, path)})
        for path in pending.get("html") or []:
            outputs.append({"kind": "html", "path": self._rel(outdir, path)})
        if has_table:
            outputs.append({"kind": "table", "path": self._rel(outdir, pending["table_path"]), **table})

        main = next(
            (o for kind in ("table", "image", "text") for o in outputs if o["kind"] == kind), None
        )
        if main is not None:
            record.update(main)
        record["outputs"] = outputs
        text = next((o for o in outputs if o["kind"] == "text"), None)
        if text is not None and main is not text:
            # `text` — то же, что текстовый вывод из `outputs`, отдельным полем: так его
            # читают jn-wait (`print: …` в строке итога) и `last.text` снимка, появившиеся
            # раньше `outputs`. Только когда главный вывод — не текст, как и было
            record["text"] = text["path"]

        try:
            outdir.append(record)
            outdir.prune(ex.cell_id, self._history_limit)
        except Exception as e:
            self._rpc.log("error", f"не удалось записать вывод: {type(e).__name__}: {e}")

    @staticmethod
    def _rel(outdir: Any, path: str | Any) -> str:
        from pathlib import Path

        try:
            return str(Path(str(path)).relative_to(outdir.base))
        except ValueError:
            return str(path)

    def table_page(
        self, path: str, offset: int = 0, limit: int = 100, cols=None, order_by=None
    ) -> dict[str, Any]:
        return frames.page(path, offset=offset, limit=limit, cols=cols, order_by=order_by)

    def _emit_done(self, ex: Exec) -> None:
        self._emit(
            Ev.EXEC_DONE,
            ex,
            False,
            status=ex.status,
            duration_ms=ex.duration_ms,
            execution_count=ex.execution_count,
            user_expressions=ex.user_expressions or None,
        )

    def _emit(self, ev: str, ex: Exec, late: bool, **data: Any) -> None:
        if late:
            data["late"] = True
        self._rpc.event(ev, cell_id=ex.cell_id, run_id=ex.run_id, **data)
