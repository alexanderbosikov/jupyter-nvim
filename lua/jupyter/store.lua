-- История прогонов с диска (ARCHITECTURE.md §7, §13.1 идеи).
--
-- Сайдкар пишет `.jupyter-out/<ноутбук>/index.jsonl`: по строке на прогон. Здесь эти записи
-- читаются обратно и превращаются в такой же объект прогона, какой рисует drawer. Значит
-- вывод вчерашней ячейки виден сразу при открытии файла, без перезапуска и без ядра вообще.
--
-- Ключ — тот же cell-id, что лежит в тексте документа (cellid.lua). Поэтому история находится
-- и снаружи nvim: `python -m jupyter_nvim.cli <файл> <id>`.

local M = {}

---Смещение локальной зоны от UTC в секундах.
local function utc_offset()
    local now = os.time()
    return os.difftime(now, os.time(os.date("!*t", now)))
end

---ISO-время из индекса (оно в UTC) в локальное «дд.мм чч:мм».
---@param iso string|nil
---@return string|nil
function M.local_time(iso)
    if type(iso) ~= "string" then
        return nil
    end
    local y, mo, d, h, mi = iso:match("^(%d+)-(%d+)-(%d+)T(%d+):(%d+)")
    if not y then
        return nil
    end
    local epoch = os.time({
        year = tonumber(y),
        month = tonumber(mo),
        day = tonumber(d),
        hour = tonumber(h),
        min = tonumber(mi),
        sec = 0,
        isdst = false,
    }) + utc_offset()
    return os.date("%d.%m %H:%M", epoch)
end

---Каталог, где у этого ноутбука лежит всё своё: индекс прогонов, файлы выводов,
---черновик несохранённого буфера.
---
---Отдельной функцией, потому что правило нужно не только истории: draft.lua кладёт свои
---файлы туда же, и второе описание этого пути разошлось бы с первым на первом же
---ноутбуке с точкой в имени.
---@param notebook string|nil путь к файлу ноутбука
---@param out_dir string|nil
---@return string|nil
function M.base_for(notebook, out_dir)
    if type(notebook) ~= "string" or notebook == "" then
        return nil
    end
    return vim.fs.joinpath(
        vim.fn.fnamemodify(notebook, ":h"),
        out_dir or ".jupyter-out",
        vim.fn.fnamemodify(notebook, ":t:r")
    )
end

---@class jupyter.Store
local Store = {}
Store.__index = Store

---@param opts table notebook (путь к файлу), out_dir
function M.new(opts)
    local notebook = opts.notebook
    return setmetatable({
        notebook = notebook,
        out_dir = opts.out_dir or ".jupyter-out",
        base = M.base_for(notebook, opts.out_dir),
        history = {},
        loaded = false,
    }, Store)
end

function Store:index_path()
    return self.base and vim.fs.joinpath(self.base, "index.jsonl") or nil
end

---Перечитать индекс. Дешёво: одна строка на прогон.
---@return integer прочитано записей
function Store:load()
    self.history = {}
    self.loaded = true
    local path = self:index_path()
    if not path or vim.fn.filereadable(path) == 0 then
        return 0
    end

    local count = 0
    for _, line in ipairs(vim.fn.readfile(path)) do
        if line:match("%S") then
            -- luanil: без него JSON null превращается в vim.NIL (userdata), которая
            -- проходит проверку `if not record.path` и падает уже в vim.fs.joinpath.
            -- В индексе null стоит у каждой записи без файла вывода.
            local ok, record = pcall(vim.json.decode, line, { luanil = { object = true, array = true } })
            -- обрезанная строка после падения не должна терять остальные
            if ok and type(record) == "table" and record.cell_id then
                self.history[record.cell_id] = self.history[record.cell_id] or {}
                table.insert(self.history[record.cell_id], record)
                count = count + 1
            end
        end
    end
    return count
end

function Store:ensure_loaded()
    if not self.loaded then
        self:load()
    end
end

---@param cell_id string
---@return table[] записи в порядке выполнения
function Store:records_of(cell_id)
    self:ensure_loaded()
    return self.history[cell_id] or {}
end

---@param cell_id string
---@return table|nil
function Store:last_record(cell_id)
    local records = self:records_of(cell_id)
    return records[#records]
end

---Абсолютный путь к файлу вывода: в индексе он относительный (§7).
---@param record table
---@return string|nil
function Store:path_of(record)
    if not record or type(record.path) ~= "string" or not self.base then
        return nil -- проверяем тип, а не истинность: с userdata joinpath падает
    end
    return vim.fs.joinpath(self.base, record.path)
end

---Все выводы прогона: `outputs`, а у записей до него — единственный `kind`/`path`.
---Порядок — порядок показа: текст, картинки, html, таблица. Таблица у старых записей
---берёт размеры с самой записи — там они и лежали.
---@param record table
---@return table[] { kind, path, rows?, cols?, schema? }
function M.outputs_of(record)
    if type(record.outputs) == "table" then
        return record.outputs
    end
    local found = {}
    -- промежуточный формат: print рядом с таблицей или картинкой — в поле `text`
    if type(record.text) == "string" then
        table.insert(found, { kind = "text", path = record.text })
    end
    if type(record.path) == "string" then
        table.insert(found, { kind = record.kind, path = record.path })
    end
    return found
end

---Собрать из записи объект прогона — такой же, какой рисует drawer.
---@param record table
---@return jupyter.Run|nil
function Store:to_run(record)
    if not record then
        return nil
    end
    local run = {
        cell_id = record.cell_id,
        run_id = record.run_id,
        status = record.status or "ok",
        duration_ms = record.duration_ms,
        lines = {},
        historical = true, -- drawer покажет это в статусе
        record = record,
        code_sha = record.code_sha,
        execution_count = record.execution_count,
        at = M.local_time(record.started_at),
    }

    -- выводы группами, в порядке записи (§7): текст, картинки, html, таблица
    for _, output in ipairs(M.outputs_of(record)) do
        local file = self:path_of(output)
        if output.kind == "table" then
            run.table = {
                path = file,
                rows = output.rows or record.rows,
                cols = output.cols or record.cols,
                schema = output.schema or record.schema,
            }
            table.insert(run.lines, ("[таблица] %s строк × %s колонок"):format(run.table.rows, run.table.cols))
        elseif output.kind == "image" then
            table.insert(run.lines, "[картинка] " .. (file or ""))
            run.images = run.images or {}
            table.insert(run.images, { path = file, line = #run.lines })
        elseif output.kind == "html" then
            table.insert(run.lines, "[html] " .. (file or ""))
        elseif file and vim.fn.filereadable(file) == 1 then
            vim.list_extend(run.lines, vim.fn.readfile(file))
        end
    end
    if #run.lines == 0 and record.ename then
        run.lines = { record.ename }
    end

    if record.ename then
        run.error = { code = record.ename }
    end
    return run
end

---Последний прогон ячейки как объект для отрисовки.
---@param cell_id string
---@return jupyter.Run|nil
function Store:last_run(cell_id)
    return self:to_run(self:last_record(cell_id))
end

---Наибольший номер прогона в индексе — с него продолжается счётчик новой жизни nvim.
---@return integer
function Store:max_run_id()
    self:ensure_loaded()
    local max = 0
    for _, records in pairs(self.history) do
        for _, record in ipairs(records) do
            if type(record.run_id) == "number" and record.run_id > max then
                max = record.run_id
            end
        end
    end
    return max
end

---Самый свежий прогон по всем ячейкам: чем заполнить окно при открытии ноутбука.
---@return table|nil
function Store:latest_record()
    self:ensure_loaded()
    local newest
    for _, records in pairs(self.history) do
        local last = records[#records]
        if last and (not newest or (last.run_id or 0) > (newest.run_id or 0)) then
            newest = last
        end
    end
    return newest
end

---Id всех ячеек, о которых знаем историю.
---@return string[]
function Store:cell_ids()
    self:ensure_loaded()
    local ids = {}
    for cell_id in pairs(self.history) do
        ids[#ids + 1] = cell_id
    end
    table.sort(ids)
    return ids
end

---Сколько прогонов знаем по всем ячейкам.
---@return integer cells, integer runs
function Store:size()
    self:ensure_loaded()
    local cells_count, runs = 0, 0
    for _, records in pairs(self.history) do
        cells_count = cells_count + 1
        runs = runs + #records
    end
    return cells_count, runs
end

return M
