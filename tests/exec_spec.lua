-- Логика запуска и накопления вывода. Ядро здесь подменено заглушкой: проверяется
-- ровно то, что решает Lua — result_expr (§7.1) и отбраковка устаревших прогонов (§4.4).

local cellid = require("jupyter.cellid")
local exec = require("jupyter.exec")
local cells = require("jupyter.cells")

local function stub_kernel()
    local k = { sent = {}, handlers = {} }
    k.sidecar = {
        on = function(_, _, fn) table.insert(k.handlers, fn) end,
    }
    -- у настоящего sidecar:on сигнатура (self, ev, fn); заглушка принимает то же
    k.sidecar.on = function(_, _ev, fn) table.insert(k.handlers, fn) end
    k.execute = function(_, args, cb)
        table.insert(k.sent, args)
        k._last_cb = cb
    end
    k.emit = function(msg)
        for _, fn in ipairs(k.handlers) do fn(msg) end
    end
    return k
end

local function buffer(lines, filetype)
    local buf = vim.api.nvim_create_buf(false, true)
    vim.api.nvim_buf_set_lines(buf, 0, -1, false, lines)
    vim.bo[buf].filetype = filetype or "python"
    return buf
end

describe("result_expr", function()
    it("обычная ячейка — её собственный результат, выражение за сайдкаром", function()
        assert.is_nil(exec.result_expr("import polars as pl\npl.DataFrame({})"))
    end)

    it("голый %%sql кладёт результат в df_temp", function()
        assert.equals("df_temp", exec.result_expr("%%sql\nselect 1"))
    end)

    it("df_name= из магики выигрывает", function()
        assert.equals("orders", exec.result_expr("%%sql df_name=orders limit=0\nselect 1"))
        assert.equals("orders", exec.result_expr("%%sql limit=5000 df_name=orders\nselect 1"))
    end)

    it("магика считается только в первой строке", function()
        assert.is_nil(exec.result_expr("x = 1\n%%sql df_name=orders"))
    end)
end)

describe("запуск", function()
    local k, ex, buf, updates

    before_each(function()
        k = stub_kernel()
        updates = {}
        ex = exec.new({ kernel = k, on_update = function(run) table.insert(updates, run) end }):attach()
        buf = buffer({ "# %%", 'print("раз")', "# %%", 'print("два")' })
    end)

    it("номер прогона продолжает историю с диска, а не начинается с 1", function()
        local last = 11
        local e = exec.new({ kernel = k, last_run_id = function() return last end }):attach()
        assert.equals(12, e:run_at(buf, 2).run_id)
        assert.equals(13, e:run_at(buf, 4).run_id)
        last = 20 -- индекс дописала другая жизнь nvim
        assert.equals(21, e:run_at(buf, 2).run_id)
    end)

    it("отправляет код ячейки с её cell_id и result_expr", function()
        local run = ex:run_at(buf, 2)

        assert.equals(1, #k.sent)
        local id = cellid.of(buf, cells.at(buf, 2))
        assert.is_truthy(id and id:match("^%x%x%x%x$"), "id должен быть записан в маркер")
        assert.same({
            cell_id = id,
            run_id = 1,
            code = 'print("раз")',
        }, k.sent[1])
        -- отправлен, но ещё не выполняется: ядро возьмёт его в работу, когда дойдёт
        assert.equals("queued", run.status)
    end)

    it("пустую ячейку не отправляет", function()
        local empty = buffer({ "# %%", "", "   " })

        assert.is_nil(ex:run_at(empty, 2))
        assert.equals(0, #k.sent)
    end)

    it("run_all идёт по всем ячейкам, from_row — только с текущей", function()
        ex:run_all(buf)
        local first = cellid.of(buf, cells.at(buf, 2))
        local second = cellid.of(buf, cells.at(buf, 4))
        assert.same({ first, second }, { k.sent[1].cell_id, k.sent[2].cell_id })
        assert.are_not.equals(first, second)

        k.sent = {}
        ex:run_all(buf, 4)
        assert.equals(1, #k.sent)
        assert.equals(second, k.sent[1].cell_id)
    end)

    it("копит поток строками и перерисовывает по replace_last", function()
        local run = ex:run_at(buf, 2)
        k.emit({ ev = "stream", cell_id = run.cell_id, run_id = run.run_id,
                 data = { name = "stdout", ops = { { op = "append", text = "50%" } } } })
        k.emit({ ev = "stream", cell_id = run.cell_id, run_id = run.run_id,
                 data = { name = "stdout", ops = { { op = "replace_last", text = "100%" } } } })

        assert.same({ "100%" }, run.lines)
    end)

    it("replace_last в stdout не трогает строку stderr", function()
        -- на стороне сайдкара это разные потоки со своей нумерацией, а показываем
        -- мы их одним списком: без учёта хвоста по потоку "\r" затёр бы чужую строку
        local run = ex:run_at(buf, 2)
        local function stream(name, op, text)
            k.emit({ ev = "stream", cell_id = run.cell_id, run_id = run.run_id,
                     data = { name = name, ops = { { op = op, text = text } } } })
        end

        stream("stdout", "append", "прогресс 1")
        stream("stderr", "append", "предупреждение")
        stream("stdout", "replace_last", "прогресс 2")

        assert.same({ "прогресс 2", "предупреждение" }, run.lines)
    end)

    it("события устаревшего прогона отбрасываются", function()
        local first = ex:run_at(buf, 2)
        local second = ex:run_at(buf, 2)
        assert.equals(first.cell_id, second.cell_id)

        k.emit({ ev = "stream", cell_id = first.cell_id, run_id = first.run_id,
                 data = { name = "stdout", ops = { { op = "append", text = "от прошлого запуска" } } } })
        k.emit({ ev = "stream", cell_id = second.cell_id, run_id = second.run_id,
                 data = { name = "stdout", ops = { { op = "append", text = "от текущего" } } } })

        assert.same({ "от текущего" }, second.lines)
        assert.equals(second, ex:run_for(first.cell_id))
    end)

    it("таблицу запоминает отдельно от строк", function()
        local run = ex:run_at(buf, 2)
        k.emit({ ev = "result", cell_id = run.cell_id, run_id = run.run_id,
                 data = { kind = "table", path = "/tmp/a.parquet", rows = 1240, cols = 7 } })

        assert.equals("/tmp/a.parquet", run.table.path)
        assert.equals(1240, run.table.rows)
        assert.is_truthy(run.lines[1]:find("1240"))
    end)

    it("ошибку ядра кладёт трейсбеком в вывод", function()
        local run = ex:run_at(buf, 2)
        k.emit({ ev = "exec.error", cell_id = run.cell_id, run_id = run.run_id,
                 data = { ename = "ZeroDivisionError", evalue = "division by zero",
                          traceback = { "Traceback", "ZeroDivisionError" } } })
        k.emit({ ev = "exec.done", cell_id = run.cell_id, run_id = run.run_id,
                 data = { status = "error", duration_ms = 12 } })

        assert.equals("ZeroDivisionError", run.error.code)
        assert.equals("error", run.status)
        assert.same({ "Traceback", "ZeroDivisionError" }, run.lines)
    end)

    it("clear_output очищает накопленное", function()
        local run = ex:run_at(buf, 2)
        k.emit({ ev = "stream", cell_id = run.cell_id, run_id = run.run_id,
                 data = { name = "stdout", ops = { { op = "append", text = "старое" } } } })
        k.emit({ ev = "clear_output", cell_id = run.cell_id, run_id = run.run_id, data = { wait = false } })

        assert.same({}, run.lines)
    end)

    it("отказ на execute превращается в видимую строку вывода", function()
        local run = ex:run_at(buf, 2)
        k._last_cb({ code = "kernel_dead", msg = "ядро умерло" })

        assert.equals("error", run.status)
        assert.is_truthy(run.lines[1]:find("ядро умерло"))
    end)

    it("зовёт on_update на каждое изменение", function()
        local run = ex:run_at(buf, 2)
        local before = #updates
        k.emit({ ev = "exec.done", cell_id = run.cell_id, run_id = run.run_id, data = { status = "ok" } })

        assert.is_true(#updates > before)
    end)
end)

describe("признак нового прогона", function()
    it("новый прогон помечен, обновления — нет", function()
        local k = stub_kernel()
        local flags = {}
        local ex = exec.new({
            kernel = k,
            on_update = function(_, is_new) table.insert(flags, is_new) end,
        }):attach()
        local buf = vim.api.nvim_create_buf(false, true)
        vim.api.nvim_buf_set_lines(buf, 0, -1, false, { "# %%", 'print("раз")' })
        vim.bo[buf].filetype = "python"

        local run = ex:run_at(buf, 2)
        k.emit({ ev = "exec.done", cell_id = run.cell_id, run_id = run.run_id, data = { status = "ok" } })

        assert.same({ true, false }, flags)
    end)
end)

describe("repr и таблица", function()
    it("текстовый repr заменяется, когда приходит таблица", function()
        local k = stub_kernel()
        local ex = exec.new({ kernel = k }):attach()
        local buf = vim.api.nvim_create_buf(false, true)
        vim.api.nvim_buf_set_lines(buf, 0, -1, false, { "# %%", "df" })
        vim.bo[buf].filetype = "python"

        local run = ex:run_at(buf, 2)
        k.emit({ ev = "stream", cell_id = run.cell_id, run_id = run.run_id,
                 data = { name = "stdout", ops = { { op = "append", text = "▶ Выполняю запрос..." } } } })
        k.emit({ ev = "result", cell_id = run.cell_id, run_id = run.run_id,
                 data = { kind = "text", text = "┌─────┐\n│ n   │\n└─────┘" } })
        assert.equals(4, #run.lines, "repr сначала попадает в вывод")

        k.emit({ ev = "result", cell_id = run.cell_id, run_id = run.run_id,
                 data = { kind = "table", path = "/tmp/a.parquet", rows = 50, cols = 2 } })

        assert.same({ "▶ Выполняю запрос...", "[таблица] 50 строк × 2 колонок" }, run.lines)
        assert.is_falsy(run.has_text_result, "предпросмотр больше не подавляется")
    end)

    it("картинки копятся списком, маркеры съезжают вместе с вырезанным repr", function()
        local k = stub_kernel()
        local ex = exec.new({ kernel = k }):attach()
        local buf = vim.api.nvim_create_buf(false, true)
        vim.api.nvim_buf_set_lines(buf, 0, -1, false, { "# %%", "df" })
        vim.bo[buf].filetype = "python"

        local run = ex:run_at(buf, 2)
        local function emit(ev, data)
            k.emit({ ev = ev, cell_id = run.cell_id, run_id = run.run_id, data = data })
        end
        emit("result", { kind = "text", text = "┌──┐\n└──┘" })
        emit("display", { kind = "image", path = "/tmp/1.png" })
        emit("display", { kind = "image", path = "/tmp/1-2.png" })
        emit("result", { kind = "table", path = "/tmp/a.parquet", rows = 2, cols = 1 })

        assert.same({ { path = "/tmp/1.png", line = 1 }, { path = "/tmp/1-2.png", line = 2 } }, run.images)
        assert.equals("[картинка] /tmp/1.png", run.lines[1])
        assert.equals("[картинка] /tmp/1-2.png", run.lines[2])
    end)

    it("\\r после вырезанного repr переписывает свою строку, а не чужую", function()
        local k = stub_kernel()
        local ex = exec.new({ kernel = k }):attach()
        local buf = vim.api.nvim_create_buf(false, true)
        vim.api.nvim_buf_set_lines(buf, 0, -1, false, { "# %%", "df" })
        vim.bo[buf].filetype = "python"

        local run = ex:run_at(buf, 2)
        local function emit(ev, data)
            k.emit({ ev = ev, cell_id = run.cell_id, run_id = run.run_id, data = data })
        end
        emit("result", { kind = "text", text = "┌──┐\n│n │\n└──┘" })
        emit("stream", { name = "stdout", ops = { { op = "append", text = "10%" } } })
        emit("display", { kind = "image", path = "/tmp/1.png" })
        emit("result", { kind = "table", path = "/tmp/a.parquet", rows = 2, cols = 1 })
        emit("stream", { name = "stdout", ops = { { op = "replace_last", text = "100%" } } })

        assert.same({ "100%", "[картинка] /tmp/1.png", "[таблица] 2 строк × 1 колонок" }, run.lines)
    end)

    it("текст без таблицы остаётся как есть", function()
        local k = stub_kernel()
        local ex = exec.new({ kernel = k }):attach()
        local buf = vim.api.nvim_create_buf(false, true)
        vim.api.nvim_buf_set_lines(buf, 0, -1, false, { "# %%", "2 + 2" })
        vim.bo[buf].filetype = "python"

        local run = ex:run_at(buf, 2)
        k.emit({ ev = "result", cell_id = run.cell_id, run_id = run.run_id,
                 data = { kind = "text", text = "4" } })

        assert.same({ "4" }, run.lines)
    end)
end)

-- Очередь против выполнения. execute_request уходит ядру сразу для всех ячеек, а
-- выполняются они по одной, поэтому «Выполнить все» показывало «выполняется» под каждой.
-- Момент, когда очередь стала работой, приносит exec.started.
describe("очередь и выполнение", function()
    local k, ex, buf

    before_each(function()
        k = stub_kernel()
        ex = exec.new({ kernel = k, on_update = function() end }):attach()
        buf = buffer({ "# %%", 'print("раз")', "# %%", 'print("два")' })
    end)

    it("свежий прогон стоит в очереди, а не выполняется", function()
        local run = ex:run_at(buf, 2)

        assert.equals("queued", run.status)
        assert.equals("[*] ⏳ в очереди", require("jupyter.ui.status").text_of(run))
    end)

    it("exec.started переводит его в выполнение", function()
        local run = ex:run_at(buf, 2)

        k.emit({
            ev = "exec.started",
            cell_id = run.cell_id,
            run_id = run.run_id,
            data = { started_at = "2026-09-10T06:00:00Z" },
        })

        assert.equals("running", run.status)
        assert.equals("2026-09-10T06:00:00Z", run.started_at)
        assert.equals("[*] ⏳ выполняется", require("jupyter.ui.status").text_of(run))
    end)

    it("две ячейки: работает одна, вторая ждёт", function()
        local first = ex:run_at(buf, 2)
        local second = ex:run_at(buf, 4)

        k.emit({ ev = "exec.started", cell_id = first.cell_id, run_id = first.run_id, data = {} })

        assert.equals("running", first.status)
        assert.equals("queued", second.status, "вторая ещё в очереди ядра")
    end)

    it("exec.done закрывает прогон независимо от того, был ли exec.started", function()
        local run = ex:run_at(buf, 2)

        k.emit({ ev = "exec.done", cell_id = run.cell_id, run_id = run.run_id,
            data = { status = "ok", duration_ms = 12 } })

        assert.equals("ok", run.status)
        assert.equals(12, run.duration_ms)
    end)
end)

describe("запрет запуска", function()
    it("ячейку, которую держит агент, не запускает", function()
        -- заявку агент открывает по id, поэтому у держимой ячейки он уже есть;
        -- у соседки, которую ещё не запускали, id нет — и это честный ответ, а не "0002"
        local buf = buffer({ '# %% jncell="a1b2"', "x = 1", "# %%", "y = 2" })
        local asked = {}
        local ex = exec.new({
            kernel = stub_kernel(),
            blocked = function(cell_id)
                table.insert(asked, cell_id or "<без id>")
                return cell_id == "a1b2" -- первую держит агент
            end,
        })

        local runs = ex:run_all(buf)

        assert.equals(1, #runs, "вторая ячейка выполняется как обычно")
        assert.same({ "a1b2", "<без id>" }, asked, "спрашивают про каждую")
    end)

    it("отказ не оставляет id в документе", function()
        local buf = buffer({ "# %%", "x = 1" })
        local ex = exec.new({ kernel = stub_kernel(), blocked = function() return true end })

        assert.equals(0, #ex:run_all(buf))
        assert.is_nil(
            vim.api.nvim_buf_get_lines(buf, 0, 1, false)[1]:match("jncell"),
            "спрашивают до cellid.ensure, поэтому документ не тронут"
        )
    end)
end)

describe("идентичность ячейки", function()
    local ex, buf

    before_each(function()
        ex = exec.new({ kernel = stub_kernel() }):attach()
        buf = buffer({ "# %%", 'print("раз")', "# %%", 'print("два")' })
    end)

    it("до первого запуска id нет: сопоставлять ячейку не по чему", function()
        assert.is_nil(exec.cell_id(buf, cells.at(buf, 2)))
    end)

    it("ячейка, вставленная в запущенный ноутбук, не забирает чужой прогон", function()
        local run = ex:run_at(buf, 2)
        assert.equals("queued", run.status)

        -- новая ячейка появляется ВЫШЕ запущенной: номера всех ячеек ниже сдвигаются
        vim.api.nvim_buf_set_lines(buf, 0, 0, false, { "# %%", 'print("новая")' })

        assert.is_nil(exec.cell_id(buf, cells.at(buf, 2)), "у новой ячейки id ещё нет")
        assert.is_nil(ex:run_for(exec.cell_id(buf, cells.at(buf, 2))), "и чужого прогона тоже")
        assert.equals(
            run,
            ex:run_for(exec.cell_id(buf, cells.at(buf, 4))),
            "а запущенная ячейка со своим прогоном не рассталась, хотя её номер изменился"
        )
    end)

    it("ячейке, которой id записать некуда, он считается от содержимого", function()
        -- код до первого маркера: строки для `jncell` нет
        local pre = buffer({ "import polars as pl", "# %%", 'print("раз")' })

        local id = exec.cell_id(pre, cells.at(pre, 1))

        assert.is_truthy(id and id:match("^%x%x%x%x%x%x%x%x$"), "восемь hex: с jncell не совпадёт")
        assert.equals(id, exec.cell_id(pre, cells.at(pre, 1)), "тот же текст — тот же id")
    end)

    it("id ячейки без маркера не зависит от того, что появилось ниже", function()
        local pre = buffer({ "import polars as pl", "# %%", 'print("раз")' })
        local before = exec.cell_id(pre, cells.at(pre, 1))

        vim.api.nvim_buf_set_lines(pre, 1, 1, false, { "# %%", 'print("новая")' })

        assert.equals(before, exec.cell_id(pre, cells.at(pre, 1)))
    end)
end)
