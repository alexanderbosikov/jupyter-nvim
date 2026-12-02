-- Прерывание агентом (jupyter.agent_interrupt): бьёт по ядру, а не по ячейке, поэтому
-- `cell` — защита от снятия чужого прогона; в ответе — что прервано и что снято из очереди.

local jupyter = require("jupyter")
local agent = require("jupyter.agent")

describe("прерывание агентом", function()
    local buf, path, s, interrupts

    before_each(function()
        agent._reset()
        jupyter.setup({})
        path = vim.fn.tempname() .. ".py"
        vim.fn.writefile({ '# %% jncell="aa01"', "a = 1", '# %% jncell="bb02"', "b = 2" }, path)
        vim.cmd.edit(path)
        vim.bo.filetype = "python"
        buf = vim.api.nvim_get_current_buf()
        s = jupyter.session(buf)
        s.started = true
        s.kernel.execute = function() end
        interrupts = 0
        s.kernel.interrupt = function()
            interrupts = interrupts + 1
        end
        vim.cmd("enew")
    end)

    after_each(function()
        jupyter.detach(buf)
        vim.cmd("silent! %bwipeout!")
    end)

    local function start_two()
        local a = jupyter.agent_run({ notebook = path, cell = "aa01" })
        local b = jupyter.agent_run({ notebook = path, cell = "bb02" })
        s.exec:run_for("aa01").status = "running"
        return a, b
    end

    it("прерывает выполняющуюся, в ответе она и снятая очередь", function()
        local a, b = start_two()
        local res = jupyter.agent_interrupt({ notebook = path })
        assert.is_true(res.ok, res.msg)
        assert.same({ cell_id = "aa01", run_id = a.run_id }, res.interrupted)
        assert.same({ "bb02:" .. b.run_id }, res.dropped)
        assert.equals(1, interrupts)
    end)

    it("с cell — только если выполняется именно она", function()
        start_two()
        local res = jupyter.agent_interrupt({ notebook = path, cell = "bb02" })
        assert.is_false(res.ok)
        assert.equals("queued", res.reason)
        assert.equals("aa01", res.running)
        assert.equals(0, interrupts)

        assert.is_true(jupyter.agent_interrupt({ notebook = path, cell = "aa01" }).ok)
        assert.equals(1, interrupts)
    end)

    it("ничего не выполняется — ядро не трогает", function()
        local res = jupyter.agent_interrupt({ notebook = path })
        assert.is_true(res.ok)
        assert.is_nil(res.interrupted)
        assert.equals(0, interrupts)
        assert.equals("not_running", jupyter.agent_interrupt({ notebook = path, cell = "aa01" }).reason)
    end)

    it("без ядра — отказ", function()
        s.started = false
        assert.equals("no_kernel", jupyter.agent_interrupt({ notebook = path }).reason)
    end)
end)
