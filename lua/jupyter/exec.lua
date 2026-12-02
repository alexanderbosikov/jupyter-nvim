-- Запуск ячеек и накопление их вывода.
--
-- Здесь живут два решения из ARCHITECTURE.md:
--
--   §4.4 — отбраковка по run_id. Событие с чужим run_id к текущему прогону не применяется:
--          так вывод повторного запуска не смешивается с выводом предыдущего;
--   §7.1 — result_expr, то есть ЧТО сериализовать в parquet, решает Lua, потому что только
--          она разбирает магику. Магика вида "%%sql df_name=orders limit=0" кладёт результат
--          в переменную orders, голая "%%sql" — в df_temp.
--
-- Нюанс про replace_last: stdout и stderr на стороне сайдкара — отдельные потоки со своей
-- нумерацией строк, а показываем мы их в одном списке. Поэтому запоминаем, какая строка
-- списка была последней для каждого потока: иначе "\r" в stdout перерисует строку stderr.

local cellid = require("jupyter.cellid")
local cells = require("jupyter.cells")

local M = {}

---Состояния, из которых прогон уже не выйдет.
M.DONE = { ok = true, error = true, aborted = true }

---Прогон завершён?
---
---Отдельный предикат, а не сравнение со строкой: пока состояний было четыре, всюду
---писали `status ~= "running"`, и появление «в очереди» тихо превратило это в «готов» —
---тест с живым ядром переставал ждать и падал на пустом выводе.
---@param run jupyter.Run|nil
---@return boolean
function M.is_done(run)
    return run ~= nil and M.DONE[run.status] == true
end

---Прогон ещё в работе: стоит в очереди ядра или выполняется.
---@param run jupyter.Run|nil
---@return boolean
function M.is_busy(run)
    return run ~= nil and (run.status == "queued" or run.status == "running")
end

---@class jupyter.Run
---@field cell_id string
---@field run_id integer
---@field lines string[] вывод, как он показывается
---@field status "queued"|"running"|"ok"|"error"|"aborted"
---@field execution_count integer|nil счётчик ядра, тот самый In [12]
---@field error table|nil
---@field table table|nil результат-датафрейм: path, rows, cols, schema
---@field images { path: string, line: integer }[]|nil картинки прогона; line — строка-маркер
---  `[картинка] …` в lines (1-based), под ней окно вывода рисует саму картинку
---@field duration_ms integer|nil
---@field input_prompt string|nil ячейка ждёт `input()`; ответить из nvim пока нечем, но видно это надо

---@class jupyter.Exec
local Exec = {}
Exec.__index = Exec

---Выражение, которое сайдкар передаст ядру для сериализации результата. nil — результат самой
---ячейки, его выражение знает сайдкар (`frames.CELL_RESULT`); `_` тут не годится: ячейка,
---вернувшая None, его не сбрасывает и получила бы таблицу предыдущей.
---@param code string
---@return string|nil
function M.result_expr(code)
    local first = code:match("^[^\n]*") or ""
    local args = first:match("^%%%%sql%s*(.*)$")
    if args then
        return args:match("df_name=(%S+)") or "df_temp"
    end
    return nil
end

---@param opts table kernel, on_update, blocked, last_run_id
function M.new(opts)
    return setmetatable({
        kernel = opts.kernel,
        on_update = opts.on_update,
        -- последний номер прогона на диске: счётчик продолжает историю, а не начинается
        -- с 1 в каждой жизни nvim. С повторами номеров прогон из новой жизни путался со
        -- старым тем же номером — `prune` сносил свежую запись, файл `<номер>.txt`
        -- перезаписывался поверх чужого, «последний прогон» выбирался не тот
        last_run_id = opts.last_run_id,
        -- «эту ячейку сейчас нельзя запускать» — предикат снаружи. Здесь спрашивают, но
        -- не решают: причина (её правит агент) живёт слоем выше и до ядра не относится
        blocked = opts.blocked,
        runs = {}, -- cell_id -> jupyter.Run (текущий прогон ячейки)
        _next_run = 0,
        _stream_tail = {}, -- cell_id -> { [stream] = индекс последней строки }
    }, Exec)
end

---Подписаться на события сайдкара. Зовётся один раз после создания.
function Exec:attach()
    self.kernel.sidecar:on("*", function(msg)
        self:on_event(msg)
    end)
    return self
end

-- --- запуск ---

---Идентификатор ячейки, которой стабильный id записать НЕКУДА: код до первого `# %%`
---или файл вообще без маркеров. Считается от содержимого — восемь hex против четырёх
---у `jncell`, так что с настоящим id не пересекается ни по значению, ни по форме.
---
---Раньше тут был номер ячейки в буфере, и это была ошибка: номер сдвигается любой
---вставкой выше. Ячейка, добавленная в уже запущенный ноутбук, садилась на номер
---соседки и показывала её статус («в очереди», хотя ядру её никто не отправлял),
---а следом и её вывод. Содержимое сдвинуть нельзя — поэтому опознаём по нему.
---@param buf integer
---@param cell jupyter.Cell
---@return string
function M.anon_id(buf, cell)
    return vim.fn.sha256(cells.text(buf, cell)):sub(1, 8)
end

---Идентификатор ячейки только для чтения: в документ ничего не пишется.
---
---`nil` — это ответ «ячейка ещё ни разу не запускалась»: стабильный id появляется
---в тексте при первом запуске, и до тех пор сопоставлять ячейку с прогоном не по чему.
---Звать её прогоном соседки нельзя, поэтому именно nil, а не «что-нибудь похожее».
---@param buf integer
---@param cell jupyter.Cell
---@return string|nil
function M.cell_id(buf, cell)
    local id = cellid.of(buf, cell)
    if id then
        return id
    end
    -- через if, а не `and ... or`: `marker_row and nil or anon_id(...)` вычисляется
    -- в anon_id всегда — nil в середине тернарника уводит его в правую ветку
    if cell.marker_row then
        return nil -- есть куда записать id, но его там пока нет: ячейку не запускали
    end
    return M.anon_id(buf, cell)
end

---@param buf integer
---@param cell jupyter.Cell
---@param opts? table result_expr — что сериализовать вместо вычисленного по магике
---@return jupyter.Run|nil
function Exec:run(buf, cell, opts)
    local code = cells.text(buf, cell)
    if not code:match("%S") then
        return nil -- пустая ячейка: ядру отправлять нечего
    end

    -- Спрашиваем до `cellid.ensure`: отказ не должен оставлять в документе id, дописанный
    -- ради запуска, которого не было.
    if self.blocked and self.blocked(M.cell_id(buf, cell), cell) then
        return nil
    end

    -- Стабильный id дописывается к маркеру при первом запуске, если его там ещё нет:
    -- ячейки, созданные командами плагина или агентом, получают его сразу (§7.2), а
    -- набранные руками — здесь. Уже записанный id `ensure` возвращает как есть. Id
    -- детерминирован от содержимого, поэтому несохранённый буфер получит тот же id и
    -- не потеряет историю.
    local cell_id = cellid.ensure(buf, cell) or M.anon_id(buf, cell)
    self._next_run = math.max(self._next_run, self.last_run_id and self.last_run_id() or 0) + 1
    local run = {
        cell_id = cell_id,
        run_id = self._next_run,
        lines = {},
        -- «в очереди», а не «выполняется»: execute_request уходит ядру сразу, но
        -- выполняются они по одному. Момент, когда очередь стала работой, приносит
        -- событие exec.started (сайдкар шлёт его на iopub `status: busy`)
        status = "queued",
        -- та же формула, что в сайдкаре (hashlib.sha256(code)[:8]): по ней видно,
        -- что показанный вывод получен не из того кода, который сейчас в ячейке
        code_sha = vim.fn.sha256(code):sub(1, 8),
        kernel_generation = self.kernel.generation, -- в каком ядре (Kernel.generation)
    }
    self.runs[cell_id] = run
    self._stream_tail[cell_id] = {}

    self.kernel:execute({
        cell_id = cell_id,
        run_id = run.run_id,
        code = code,
        result_expr = (opts and opts.result_expr) or M.result_expr(code),
    }, function(err)
        if err then
            run.status = "error"
            run.error = err
            table.insert(run.lines, ("[%s] %s"):format(err.code or "ошибка", err.msg or ""))
            self:_updated(run)
        end
    end)

    self:_updated(run, true)
    return run
end

---Запустить ячейку под курсором.
---@return jupyter.Run|nil
function Exec:run_at(buf, row)
    local cell = cells.at(buf, row)
    return cell and self:run(buf, cell)
end

---Запустить все ячейки буфера; from_row — только начиная с ячейки под этой строкой.
---@return jupyter.Run[]
function Exec:run_all(buf, from_row)
    local started = {}
    local from = from_row and cells.at(buf, from_row)
    for _, cell in ipairs(cells.list(buf)) do
        if not from or cell.index >= from.index then
            local run = self:run(buf, cell)
            if run then table.insert(started, run) end
        end
    end
    return started
end

-- --- приём событий ---

function Exec:on_event(msg)
    local cell_id = msg.cell_id
    if not cell_id then
        return
    end
    local run = self.runs[cell_id]
    if not run then
        return
    end
    -- §4.4: событие устаревшего прогона к текущему не применяется
    if msg.run_id ~= run.run_id then
        return
    end

    local data = msg.data or {}
    if msg.ev == "stream" then
        run.input_prompt = nil -- ячейка снова пишет, значит ввода уже не ждёт
        self:_apply_ops(run, data.name or "stdout", data.ops or {})
    elseif msg.ev == "input_request" then
        run.input_prompt = data.prompt or ""
    elseif msg.ev == "result" or msg.ev == "display" then
        self:_apply_result(run, data)
    elseif msg.ev == "exec.error" then
        run.error = { code = data.ename, msg = data.evalue }
        -- элемент трейсбека IPython может сам содержать несколько строк
        vim.list_extend(run.lines, require("jupyter.ui.common").flatten(data.traceback))
    elseif msg.ev == "exec.started" then
        run.status = "running"
        run.started_at = data.started_at or run.started_at
    elseif msg.ev == "exec.done" then
        run.input_prompt = nil
        run.status = data.status or "ok"
        run.duration_ms = data.duration_ms
        run.execution_count = data.execution_count
    elseif msg.ev == "clear_output" then
        run.lines = {}
        run.images = nil
        self._stream_tail[cell_id] = {}
    else
        return
    end
    self:_updated(run)
end

function Exec:_apply_ops(run, stream, ops)
    local tail = self._stream_tail[run.cell_id] or {}
    self._stream_tail[run.cell_id] = tail
    for _, op in ipairs(ops) do
        if op.op == "replace_last" and tail[stream] then
            run.lines[tail[stream]] = op.text
        else
            table.insert(run.lines, op.text)
            tail[stream] = #run.lines
        end
    end
end

function Exec:_apply_result(run, data)
    if data.kind == "table" then
        -- Есть parquet — значит таблицу нарисуем сами, ровными колонками и без рамок.
        -- Свой repr polars (`┌───┬───┐`) при этом лишний: он приезжает раньше, отдельным
        -- execute_result, и в узком окне разъезжается на несколько строк на ячейку.
        if run.text_range then
            for _ = run.text_range.from, run.text_range.to do
                table.remove(run.lines, run.text_range.from)
            end
            -- маркеры картинок ниже вырезанного куска съезжают вверх вместе со строками
            local removed = run.text_range.to - run.text_range.from + 1
            for _, image in ipairs(run.images or {}) do
                if image.line > run.text_range.to then
                    image.line = image.line - removed
                end
            end
            -- и строки, которые перепишет следующий \r: иначе он затрёт чужую строку
            local tail = self._stream_tail[run.cell_id] or {}
            for stream, line in pairs(tail) do
                if line > run.text_range.to then
                    tail[stream] = line - removed
                elseif line >= run.text_range.from then
                    tail[stream] = nil
                end
            end
            run.text_range = nil
            run.has_text_result = false
        end
        run.table = data
        table.insert(run.lines, ("[таблица] %s строк × %s колонок"):format(data.rows, data.cols))
    elseif data.kind == "image" then
        -- картинок за прогон бывает несколько: каждая встаёт под свой маркер
        table.insert(run.lines, "[картинка] " .. (data.path or ""))
        run.images = run.images or {}
        table.insert(run.images, { path = data.path, line = #run.lines })
    elseif data.kind == "html" then
        table.insert(run.lines, "[html] " .. (data.path or ""))
    elseif data.text then
        -- Запоминаем, какие строки пришли из execute_result: если следом окажется, что
        -- результат — датафрейм, этот кусок заменится нашей таблицей (см. ветку выше).
        local added = vim.split(data.text, "\n", { plain = true })
        run.text_range = { from = #run.lines + 1, to = #run.lines + #added }
        run.has_text_result = true
        vim.list_extend(run.lines, added)
    end
end

---Закрыть все незавершённые прогоны ошибкой. Для случая, когда закрывать их больше некому:
---`exec.done` на каждый прогон шлёт сайдкар, и если упал он сам, прогоны так и висели бы
---«выполняется» — и в статусе под ячейкой, и в сайдбаре herdr.
---@param err table { code, msg }
function Exec:abort_busy(err)
    for _, run in pairs(self.runs) do
        if M.is_busy(run) then
            run.status = "error"
            run.error = err
            run.input_prompt = nil
            table.insert(run.lines, ("[%s] %s"):format(err.code or "ошибка", err.msg or ""))
            self:_updated(run)
        end
    end
end

---Строки прогона в виде, готовом для буфера.
---@param run jupyter.Run
---@return string[]
function M.lines_of(run)
    return require("jupyter.ui.common").flatten(run.lines)
end

---@param run jupyter.Run
---@param is_new boolean|nil прогон только что начат, а не обновлён
function Exec:_updated(run, is_new)
    if self.on_update then
        self.on_update(run, is_new == true)
    end
end

---@return jupyter.Run|nil
function Exec:run_for(cell_id)
    return self.runs[cell_id]
end

return M
