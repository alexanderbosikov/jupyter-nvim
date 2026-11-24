-- .ipynb ↔ markdown-буфер своими BufReadCmd/BufWriteCmd (lua/jupyter/ipynb.lua).
--
-- Что тут держится: на диске нет ничего, кроме ноутбука; выводы переживают `:w`; сбой
-- конвертации не оставляет ни пустого буфера, ни испорченного файла. Нужен настоящий
-- jupytext — без него тест пропускается.

local ipynb = require("jupyter.ipynb")

local available = vim.fn.exepath("jupytext") ~= ""

-- В изолированном rtp нет парсера markdown, и штатный ftplugin на FileType падает.
-- Само событие тут не проверяется — проверяется filetype.
vim.o.eventignore = "FileType"
vim.cmd("runtime! ftdetect/jupyter.lua")

local function notebook(path, cells)
    local nb = {
        nbformat = 4,
        nbformat_minor = 5,
        metadata = { kernelspec = { display_name = "Python 3", language = "python", name = "python3" } },
        cells = cells or {
            { cell_type = "markdown", id = "m1", metadata = vim.empty_dict(), source = { "# Заголовок" } },
            {
                cell_type = "code",
                id = "c1",
                execution_count = 3,
                metadata = vim.empty_dict(),
                outputs = { { output_type = "stream", name = "stdout", text = { "привет\n" } } },
                source = { "print('привет')" },
            },
        },
    }
    vim.fn.writefile({ vim.json.encode(nb) }, path)
end

local function decode(path)
    return vim.json.decode(table.concat(vim.fn.readfile(path), "\n"), { luanil = { object = true, array = true } })
end

local function lines()
    return vim.api.nvim_buf_get_lines(0, 0, -1, false)
end

describe("ipynb: свои BufReadCmd и BufWriteCmd", function()
    local dir, path

    before_each(function()
        dir = vim.fn.tempname()
        vim.fn.mkdir(dir, "p")
        path = dir .. "/nb.ipynb"
    end)

    after_each(function()
        vim.cmd("silent! %bwipeout!")
        vim.fn.delete(dir, "rf")
    end)

    it("открывает ноутбук markdown-ом и не кладёт рядом ничего", function()
        if not available then
            return
        end
        notebook(path)

        vim.cmd.edit(path)

        assert.equals("markdown", vim.bo.filetype)
        assert.is_false(vim.bo.modified)
        assert.is_true(vim.tbl_contains(lines(), "print('привет')"))
        assert.same({ "nb.ipynb" }, vim.fn.readdir(dir))
        -- `u` сразу после открытия не должен стирать ноутбук
        assert.equals(0, vim.fn.undotree().seq_last)
    end)

    it(":w сохраняет выводы, правку и не оставляет временных файлов", function()
        if not available then
            return
        end
        notebook(path)
        vim.cmd.edit(path)
        local row = vim.fn.index(lines(), "print('привет')")
        vim.api.nvim_buf_set_lines(0, row, row + 1, false, { "print('пока')" })
        local posted = false
        vim.api.nvim_create_autocmd("BufWritePost", { buffer = 0, once = true, callback = function() posted = true end })

        vim.cmd("silent write")

        assert.is_false(vim.bo.modified)
        assert.is_true(posted, "BufWritePost нужен черновику и чужим плагинам")
        assert.same({ "nb.ipynb" }, vim.fn.readdir(dir))
        local nb = decode(path)
        assert.equals(2, #nb.cells)
        assert.equals("print('пока')", table.concat(nb.cells[2].source, ""))
        assert.equals("привет\n", table.concat(nb.cells[2].outputs[1].text, ""))
        assert.equals("python3", nb.metadata.kernelspec.name)
    end)

    it(":w оставляет отметку своей записи — по ней хук агента узнаёт :w человека", function()
        if not available then
            return
        end
        notebook(path)
        vim.cmd.edit(path)
        vim.cmd("silent write")
        local st = vim.uv.fs_stat(path)
        local mark = require("jupyter.ipynb").written[vim.fn.resolve(path)]
        assert.same({ sec = st.mtime.sec, nsec = st.mtime.nsec, ino = st.ino }, mark)
    end)

    it("пустые строки в конце буфера не становятся лишней ячейкой", function()
        if not available then
            return
        end
        notebook(path)
        vim.cmd.edit(path)
        vim.api.nvim_buf_set_lines(0, -1, -1, false, { "", "  ", "" })

        vim.cmd("silent write")

        assert.equals(2, #decode(path).cells)
    end)

    it("сбой конвертации на записи не трогает файл и оставляет буфер изменённым", function()
        if not available then
            return
        end
        notebook(path)
        local before = vim.fn.readfile(path)
        vim.cmd.edit(path)
        vim.api.nvim_buf_set_lines(0, 0, 0, false, { "правка" })
        local real = ipynb.command
        ipynb.command = function()
            return { "false" }
        end
        local notify = vim.notify
        local said
        vim.notify = function(msg)
            said = msg
        end

        local ok = pcall(vim.cmd, "silent write")

        ipynb.command, vim.notify = real, notify
        assert.is_true(ok)
        assert.is_true(vim.bo.modified, "иначе :wq закрыл бы nvim с потерянной правкой")
        assert.same(before, vim.fn.readfile(path))
        assert.same({ "nb.ipynb" }, vim.fn.readdir(dir))
        assert.is_truthy(said and said:find("не записан", 1, true))
    end)

    it("битый json открывается как есть и так же пишется", function()
        notebook(path)
        vim.fn.writefile({ '{"cells": [', "oops" }, path)
        local notify = vim.notify
        vim.notify = function() end

        vim.cmd.edit(path)
        vim.wait(50) -- сообщение уходит через vim.schedule

        vim.notify = notify
        assert.equals("json", vim.bo.filetype)
        assert.same({ '{"cells": [', "oops" }, lines(), "пустой буфер стёр бы ноутбук первым же :w")

        vim.api.nvim_buf_set_lines(0, -1, -1, false, { "]}" })
        vim.cmd("silent write")
        assert.same({ '{"cells": [', "oops", "]}" }, vim.fn.readfile(path))
    end)

    it("новый ноутбук получает kernelspec из opts.kernel_name", function()
        if not available then
            return
        end
        local data = dir .. "/data"
        vim.fn.mkdir(data .. "/kernels/proba", "p")
        vim.fn.writefile({ vim.json.encode({ display_name = "Проба", language = "python", argv = {} }) },
            data .. "/kernels/proba/kernel.json")
        local saved_env, saved_mod = vim.env.JUPYTER_DATA_DIR, package.loaded["jupyter"]
        vim.env.JUPYTER_DATA_DIR = data
        package.loaded["jupyter"] = { config = { kernel_name = "proba" } }

        vim.cmd.edit(path)
        assert.same(ipynb.STARTER, lines())
        assert.equals("markdown", vim.bo.filetype)
        vim.api.nvim_buf_set_lines(0, 0, -1, false, { "```python", "x = 1", "```" })
        vim.cmd("silent write")

        vim.env.JUPYTER_DATA_DIR, package.loaded["jupyter"] = saved_env, saved_mod
        local nb = decode(path)
        assert.same({ name = "proba", display_name = "Проба", language = "python" }, nb.metadata.kernelspec)
        assert.equals("x = 1", table.concat(nb.cells[1].source, ""))
    end)

    it("пустой файл открывается новым ноутбуком и пишется с метаданными", function()
        if not available then
            return
        end
        vim.fn.writefile({}, path)
        vim.cmd.edit(path)
        assert.same(ipynb.STARTER, lines())
        assert.equals("markdown", vim.bo.filetype)

        vim.cmd("silent write")

        local nb = decode(path)
        assert.equals(4, nb.nbformat)
        assert.is_not_nil(nb.metadata.kernelspec)
        assert.equals(1, #nb.cells)
        assert.equals("code", nb.cells[1].cell_type)
    end)

    it("шапку с метаданными не показывает, а :w их сохраняет", function()
        if not available then
            return
        end
        notebook(path)
        vim.cmd.edit(path)
        assert.equals("# Заголовок", lines()[1])
        assert.is_false(vim.list_contains(lines(), "jupyter:"))

        vim.api.nvim_buf_set_lines(0, -1, -1, false, { "", "```python", "z = 3", "```" })
        vim.cmd("silent write")

        local nb = decode(path)
        assert.equals("python3", nb.metadata.kernelspec.name)
        assert.equals(3, #nb.cells)
    end)

    it(":w не делает sql основным языком, когда sql-ячеек больше, чем python", function()
        if not available then
            return
        end
        local function code(id, src)
            return { cell_type = "code", id = id, execution_count = vim.NIL, metadata = vim.empty_dict(),
                outputs = {}, source = { src } }
        end
        notebook(path, {
            code("c1", "%%sql\nselect 1"),
            code("c2", "x = 1"),
            code("c3", "%%sql df_name=a\nselect 2"),
        })
        vim.cmd.edit(path)
        assert.is_true(vim.list_contains(lines(), "```sql"))

        vim.api.nvim_buf_set_lines(0, -1, -1, false, { "", "```sql", "select 3", "```" })
        vim.cmd("silent write")

        local nb = decode(path)
        local src = vim.tbl_map(function(c) return table.concat(c.source, "") end, nb.cells)
        assert.same({ "%%sql\nselect 1", "x = 1", "%%sql df_name=a\nselect 2", "%%sql\nselect 3" }, src)
        assert.is_nil(nb.cells[3].metadata.magic_args)
        assert.equals("python3", nb.metadata.kernelspec.name)
        assert.is_nil(nb.metadata.jupytext)
    end)

    it("новый ноутбук заполняется из vim.g.jupyter_new_notebook", function()
        if not available then
            return
        end
        vim.g.jupyter_new_notebook = function(p)
            return { "# " .. vim.fn.fnamemodify(p, ":t:r"), "", "```python", "import nb_utils", "```" }
        end
        vim.cmd.edit(path)
        vim.g.jupyter_new_notebook = nil
        assert.same({ "# nb", "", "```python", "import nb_utils", "```" }, lines())

        vim.cmd("silent write")

        local nb = decode(path)
        assert.equals(2, #nb.cells)
        assert.equals("import nb_utils", table.concat(nb.cells[2].source, ""))
    end)

    it("повторный BufRead (netrw на :Ex) не делает из ноутбука json", function()
        if not available then
            return
        end
        notebook(path)
        vim.cmd.edit(path)

        vim.cmd("doautocmd filetypedetect BufRead " .. vim.fn.fnameescape(path))

        assert.equals("markdown", vim.bo.filetype)
    end)

    it("пишет в файл под симлинком, а не на место ссылки", function()
        if not available then
            return
        end
        notebook(path)
        local link = dir .. "/link.ipynb"
        vim.uv.fs_symlink(path, link)
        vim.cmd.edit(link)
        vim.api.nvim_buf_set_lines(0, -1, -1, false, { "", "```python", "y = 2", "```" })

        vim.cmd("silent write")

        assert.equals("link", vim.uv.fs_lstat(link).type)
        assert.equals(3, #decode(path).cells)
    end)
end)

describe("ipynb: id ячеек при cell_metadata_filter: -all", function()
    local dir, path

    before_each(function()
        dir = vim.fn.tempname()
        vim.fn.mkdir(dir, "p")
        path = dir .. "/nb.ipynb"
    end)

    after_each(function()
        vim.cmd("silent! %bwipeout!")
        vim.fn.delete(dir, "rf")
    end)

    -- так выглядит ноутбук, собранный `jupytext --to ipynb` из markdown без шапки
    local function filtered()
        notebook(path, {
            {
                cell_type = "code",
                id = "c1",
                execution_count = 1,
                metadata = { jncell = "e93d", lines_to_next_cell = 2 },
                outputs = {},
                source = { "x = 1" },
            },
        })
        local nb = decode(path)
        nb.metadata.jupytext = { cell_metadata_filter = "-all", notebook_metadata_filter = "-all" }
        vim.fn.writefile({ vim.json.encode(nb) }, path)
    end

    it("id доходит до буфера, а новый id — до файла", function()
        if not available then
            return
        end
        filtered()

        vim.cmd.edit(path)

        assert.is_true(vim.tbl_contains(lines(), '```python jncell="e93d"'))
        local row = vim.fn.index(lines(), '```python jncell="e93d"')
        vim.api.nvim_buf_set_lines(0, row, row + 1, false, { '```python jncell="beef"' })
        vim.cmd("silent write")
        assert.equals("beef", decode(path).cells[1].metadata.jncell)
    end)
end)

describe("ipynb.cell_filter", function()
    it("дописывает jncell к белому списку, остальное не трогает", function()
        assert.equals("jncell,-all", ipynb.cell_filter("-all"))
        assert.equals("jncell,tags,-all", ipynb.cell_filter("tags,-all"))
        assert.is_nil(ipynb.cell_filter("jncell,-all"))
        assert.is_nil(ipynb.cell_filter("-lines_to_next_cell"))
        assert.equals("all", ipynb.cell_filter("-jncell,all"))
        assert.is_nil(ipynb.cell_filter(nil))
    end)
end)

describe("ipynb.strip_header", function()
    it("срезает только шапку jupytext", function()
        assert.same({ "x" }, ipynb.strip_header({ "---", "jupyter:", "  a: 1", "---", "", "x" }))
        local rule = { "---", "", "текст", "---" }
        assert.same(rule, ipynb.strip_header(rule))
        assert.same({ "---" }, ipynb.strip_header({ "---" }))
    end)
end)

describe("ipynb.trim", function()
    it("срезает только хвост из пустых строк", function()
        assert.same({ "a", "", "b" }, ipynb.trim({ "a", "", "b", "", " ", "\t" }))
        assert.same({}, ipynb.trim({ "", "" }))
        assert.same({ "a" }, ipynb.trim({ "a" }))
    end)
end)

describe("agent_new: новый ноутбук агента одним вызовом", function()
    local jupyter = require("jupyter")
    local dir, path

    before_each(function()
        jupyter.setup({})
        dir = vim.fn.tempname()
        vim.fn.mkdir(dir, "p")
        path = dir .. "/sub/01_eda.ipynb"
    end)

    after_each(function()
        vim.cmd("silent! %bwipeout!")
        vim.fn.delete(dir, "rf")
    end)

    local TEXT = table.concat({
        "# EDA",
        "",
        "```python",
        "x = 1",
        "```",
        "",
        "## Раздел",
        "",
        "```python",
        "x + 1",
        "```",
        "",
    }, "\n")

    it("создаёт .ipynb с id у каждой ячейки, окна не трогает", function()
        if not available then
            return
        end
        local win, cur = vim.api.nvim_get_current_win(), vim.api.nvim_get_current_buf()

        local res = jupyter.agent_new({ notebook = path, text = TEXT, kernel = false })

        assert.is_true(res.ok, res.msg)
        assert.equals(2, #res.cell_ids)
        assert.equals(win, vim.api.nvim_get_current_win())
        assert.equals(cur, vim.api.nvim_get_current_buf())
        assert.is_false(vim.bo[res.buf].modified, "записан")
        local nb = decode(path)
        local code = vim.tbl_filter(function(c) return c.cell_type == "code" end, nb.cells)
        assert.same({ "x = 1", "x + 1" }, vim.tbl_map(function(c)
            return type(c.source) == "table" and table.concat(c.source) or c.source
        end, code))
        local md = vim.tbl_filter(function(c) return c.cell_type == "markdown" end, nb.cells)
        assert.is_true(#md >= 2, "проза — markdown-ячейки")
        -- id переживает перечитывание: по нему агент сразу и запускает
        vim.cmd("silent! %bwipeout!")
        local again = jupyter.agent_open({ notebook = path, kernel = false })
        local text = table.concat(vim.api.nvim_buf_get_lines(again.buf, 0, -1, false), "\n")
        for _, id in ipairs(res.cell_ids) do
            assert.is_truthy(text:find(('jncell="%s"'):format(id), 1, true), id)
        end
    end)

    it("ноутбук с содержимым — отказ, файл не тронут", function()
        if not available then
            return
        end
        vim.fn.mkdir(vim.fn.fnamemodify(path, ":h"), "p")
        notebook(path)
        local before = vim.fn.readfile(path)

        local res = jupyter.agent_new({ notebook = path, text = TEXT, kernel = false })

        assert.is_false(res.ok)
        assert.equals("exists", res.reason)
        assert.same(before, vim.fn.readfile(path))
    end)

    it("не .ipynb и пустой текст — отказ", function()
        assert.equals("not_ipynb", jupyter.agent_new({ notebook = dir .. "/x.md", text = TEXT }).reason)
        assert.equals("empty", jupyter.agent_new({ notebook = path, text = "  \n" }).reason)
    end)
end)
