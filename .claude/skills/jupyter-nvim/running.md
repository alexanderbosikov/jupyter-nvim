# jupyter-nvim — running cells and waiting

```sh
# run cells af4b and 13ca of this notebook and wait for both; the cursor is left alone
$JN run "$NB" af4b 13ca
# af4b #3 ok · text · 1.2s · /w/.jupyter-out/01_eda/af4b/3.txt
#   conversion | 0.042
# 13ca #4 ok · table 1204×8 · 0.0s · cache · /w/.jupyter-out/01_eda/13ca/4.parquet · print: /w/.jupyter-out/01_eda/13ca/4.txt
#   ✓ из кэша · 1,204 строк
#   # day:Date, users:Int64
#   day,users
#   2026-10-01,1843
#   …
#   # … ещё 1199 строк из 1204
```

Under each status line, indented, comes the start of every output: the table's first 5
rows as CSV (with a `name:dtype` line), the text without blank lines and table borders —
the first lines and the last ones, where the total or the error usually is. Often that
answers "what came out" already; the whole of it is `$JN show "$NB" 13ca`. Need the
whole table anyway? Ask `run` for it up front — `--rows 200` or `--all` print the output the
way `show` does, so no second call (and do not silence `run` to call `show` after it).
`--no-preview` leaves the status lines only. Paths are absolute — read them as they are. `cache` means nb_utils served the query from
its cache (`✓ из кэша` in the output), which is why it took 0.0s; the data is as old as that
cache entry (the age is in the printed text).

Address the cell by **id**, not by line: your own edits shift the lines. `row:N` works too
(any line inside the cell). Several cells in one call queue in the kernel and run in order.
**Run it in the background** (Bash `run_in_background`) when the cells query Redshift: it
blocks until the runs are on disk, and you are woken when it exits — no polling loop of
your own. `--no-wait` only starts them and prints the pairs (`af4b:3 13ca:4`) for a later
`$JN wait "$NB" af4b:3 13ca:4`.

**Read the outcome.** A refusal stops the batch (exit 1, the reason on stderr): `no_buffer`
(notebook not open in this nvim — `jn open` it, see `SKILL.md`, Step 0), `no_cell`, `empty`, `claimed`
(a claim holds the cell: `jn done` it first), `no_python`. Do not report a run you did not
see a line for. Exit codes after the start: 0 all ok, 1 some `error`/`aborted` (the line
carries `ename`), 2 timeout (`--timeout`, default 3600 s), 3 the kernel is gone and the run
never reached disk. Paths are absolute; take the result from there (`reading.md`).

**`в этом ядре … не выполнялись ячейки выше: e93d 345e`** (stderr) — code cells above the
ones you ran that have not run in the current kernel (`row:N` for a cell without an id).
Printed once per kernel: a later `jn run` names only cells not listed before, so silence
does not mean they have run since.
The kernel restarts when the user reopens the notebook or presses restart, and their
variables are gone. If your cell needs one of them, run those first, in the same call
before yours (`$JN run "$NB" e93d 345e af4b`), rather than learning it from a `NameError`.
`ядро подхвачено живым` — the kernel was picked up alive, and the list only means "not run
since nvim attached": the variables may well be there.

What the user sees is the same as for their own key: the status under the cell («в очереди»
→ «выполняется» → ✓) and the output window opening with the run, if the notebook is on
screen (`visible`). The buffer is not saved before the run (their key does `:w`; you do not).

**Your edits stay in the buffer until it is saved — save it yourself when you finish:**
`$JN save "$NB"` (`:w` inside nvim, so jupytext converts it; prints `{"ok":true,"saved":…}`).
`jn replace` / `jn insert` (once until it is saved) and `jn done` say `буфер не сохранён` on
stderr as a reminder — until the save the `.ipynb` on disk (Lab, git, a file sent on) has
none of your cells. Do not ask the user to `:w`; the buffer is shared, so the save also
writes whatever they typed — that is fine.

`jn wait` counts only runs started under the current kernel (run numbers restart with
every nvim restart), so an old `af4b #3` from another day does not satisfy it. Without
`:run_id` it means "the cell's run": running or queued — waits for it; finished — prints
the last one at once; none yet under this kernel — waits for the first. So `jn wait "$NB"
026b && jn run …` is safe. To wait for the next new run on purpose (the user is about to
run it), add `--next`.

## Stopping a run

```sh
$JN interrupt "$NB" e93d    # Ctrl+C to the kernel — only if e93d is the cell running now
```

`jn interrupt` sends a kernel interrupt (SIGINT), like the user's `:JupyterInterrupt`: a
Redshift query is cancelled on the server by nb_utils itself — do not hunt pids in
`stv_recents`. The kernel queue is dropped (those cells end `aborted`; rerun them with `jn
run`). It prints JSON `{interrupted: {cell_id, run_id}, dropped: ["id:run"]}` and then waits
for the interrupted cell to finish (`--timeout`, default 60) — its summary line, usually
`error KeyboardInterrupt`, exit 0. Always pass the cell you mean: the interrupt hits the
kernel, not a cell, and without the id a late call kills whatever the user started next;
with it, a cell that is not running is refused (`not_running` / `queued`, plus `running`).
No cell id — interrupt whatever runs.

The first run of a cell that has no `jncell` yet — one the user typed or pasted by hand —
**modifies the document**: the plugin writes `jncell="…"` into the marker. That is expected,
but it means "just running it" is a buffer change too. Cells made by the plugin's commands or
by your `jn replace`/`jn insert` already carry their id, and running them writes nothing.

The commands in full (for a human, not for you): `:JupyterRun`, `:JupyterRunAll`,
`:JupyterRunBelow`, `:JupyterInterrupt`, `:JupyterRestart`, `:JupyterTable`,
`:JupyterSnapshot`, `:JupyterEdits`, `:JupyterLog`, `:checkhealth jupyter`.
