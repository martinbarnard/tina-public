# Claude Code Instructions — TINA

This file is intentionally short. The canonical documents are `USER-GUIDE.md`
(how TINA works), `PYTHON.md` (how to use it from Python/bash) and
`relay/RELAY.md` (the graduation procedure). Do not duplicate their content
here — duplicated detail drifts.

## TINA is the default path for orchestration work

This repo *is* TINA: a toolbox that wraps external CLI tools with capture,
timeout, retry, and structured logging. It ships in two equivalent ports:

- **`TINA/tina.py`** — stdlib-only Python 3.10+, plus the bash front door
  `bin/tina`. **Use this one wherever `pwsh` is not installed** (check with
  `command -v pwsh`).
- `TINA/TINA.psm1` — the original PowerShell 7 module (kept for pwsh hosts).

Call it rather than re-deriving what it already does.

**From bash** (simplest — output is replayed and the exit code returned; the call is logged):

```bash
bin/tina run -- git status
bin/tina run --timeout 60 --retry 2 -- gh pr list --json number
bin/tina pipeline steps.json        # ordered steps, fail-soft report
bin/tina parallel jobs.json         # concurrent commands
bin/tina log --status failed --last 10
```

**From Python** (for multi-step work, write a script in the scratchpad):

```python
import sys; sys.path.insert(0, '<absolute-path-to-repo>/TINA')
import tina
r = tina.invoke_process('git', ['--version']); r.succeeded, r.stdout
```

| When you are about to... | Use this instead |
|---|---|
| run an external CLI (`git`, `gh`, `docker`, `claude`) | `tina run --` / `invoke_process` — capture, timeout, retry, logged |
| run several commands in sequence | `tina pipeline` / `invoke_pipeline` — fail-soft, end-of-run report |
| run several commands concurrently | `tina parallel` / `start_job` + `wait_jobs` |
| hand-roll `time`, `$?` capture, `timeout`, or `2>&1` merging | stop — that is already `invoke_process`'s result object |
| work out what happened in an earlier run | `tina log` / `get_log` |
| write a throwaway script | first `tina adhoc find "<what it does>"` (TINA functions and skills come first; read a script hit with `tina adhoc show`); run new ones with `tina adhoc run script --intent "…" --keywords a,b,c -- ARGS` |

`bin/tina info` lists everything exported; `bin/tina <command> --help` and
`help(tina.<function>)` have the per-parameter detail — don't guess.

## Rules

- **Keep the two ports in step.** Same behaviour, same JSONL log schema, same
  relay. A behaviour change to one is a change to both (or a documented
  divergence in `PYTHON.md`).
- **Never add an `api_key`/`-ApiKey`-style parameter to a TINA function.**
  Arguments are logged. Surface the auth requirement to the user and let the
  orchestrated tool's own key chain handle it.
- **Adding a function?** Follow the conventions in `PYTHON.md` (Python) /
  `USER-GUIDE.md` §9 (PowerShell): verb_noun name, full docstring with an
  example, the logging contract, fail-soft result object, tests, and the
  export list (`__all__`).
- **Keep the suite green:**
  `python3 -m unittest discover -s tests/python -t tests/python`.
  Tests must never write to the real `TINA/logs/` (use `TinaTestCase`) and
  must never touch the real `~/.claude/CLAUDE.md` (always pass `path=`) or the
  real `~/.tina` store (`TinaTestCase` points `TINA_HOME` at a temp dir).

## Proactive graduation

When an ad hoc script has solved a real task **more than once**, say so and
offer to run it through the relay — don't wait to be asked. `tina adhoc
candidates` lists the scripts the store has seen reused across sessions. Scaffold it with
`bin/tina scaffold`. A skill becomes a module function only after passing
skill-creator's formal eval loop; `register_baked_function` enforces that and
will refuse without evidence on disk.
