# TINA — There Is No App

![PowerShell 7+](https://img.shields.io/badge/PowerShell-7%2B-5391FE?logo=powershell&logoColor=white)
![Tests](https://img.shields.io/badge/tests-58%20passing-brightgreen)
![Version](https://img.shields.io/badge/version-0.1.0-blue)
![Platform](https://img.shields.io/badge/platform-cross--platform-lightgrey)

**A PowerShell module that accumulates capability as a byproduct of solving real problems, rather than being designed up front.**

TINA is not an application. There is no UI, no service, no app shell — only CLI tools, composed and orchestrated, that eventually crystallize into reusable functions. The name deliberately echoes TINS ("There Is No Source", where a README regenerates code on demand) but inverts it: **there is no bespoke app to build at all.** Just a growing toolbox, and a strict procedure for deciding what earns a place in it.

This is the clean scaffold — the bootstrap infrastructure only, none of any one project's own accumulated capabilities. Grow it out with your own.

---

## The problem it solves

Every developer accumulates a graveyard of one-off scripts. Some solved a problem once and were never needed again — correctly disposable. Others quietly became load-bearing, re-derived from scratch in session after session because nobody decided they were worth keeping, and nobody could prove they worked.

TINA makes that decision explicit and evidence-based. Capability moves through exactly three stages, and nothing skips one:

```
 STAGE 1: AD HOC SCRIPT       STAGE 2: SKILL                STAGE 3: MODULE FUNCTION
 ────────────────────         ──────────────                ────────────────────────
 Written live, in-session,    Formalized into a Claude      Logic baked into TINA.psm1
 to solve the task at hand.   skill: SKILL.md + scripts,    as a named, documented,
                              with eval/test cases.         logged public function.

 Throwaway by default.        Proven enough to exist.       Proven enough to keep.
```

The gate between Stage 2 and Stage 3 is the point of the whole system. A skill graduates **only** after passing a formal eval loop with saved evidence. "I've used it a lot and it works" explicitly does not qualify — and this isn't an honor system: `Register-TINABakedFunction` throws unless the function exists, the source skill exists, and the eval evidence exists on disk.

## Who it's for

TINA assumes an AI agent — Claude Code specifically — is the persistent orchestrator that imports the module and calls its functions as the *default* path for orchestration work, not a fallback. That assumption shapes everything: structured objects instead of pretty-printed host text, complete comment-based help so a fresh session can recall what a function does without re-deriving it, and structured logs that outlive the session that produced them.

It's equally usable by a human at a prompt. But the design target is a system that gets *more* capable the longer an agent works in it.

## What's in the box

- **`Invoke-TINAProcess`** — the choke point every external CLI call passes through: full stdout/stderr capture, timeout with process-tree kill, exponential-backoff retry, configurable success exit codes, and structured logging. One entry point is what makes the whole system observable.
- **`Invoke-TINAPipeline`** — sequence named steps fail-soft: retry, skip, continue past failures, mark work downstream of a critical failure as never-attempted, and return an end-of-run report stating exactly what succeeded, failed, retried, and was skipped.
- **`Start-TINAJob` / `Wait-TINAJob`** — fan out parallel work and collect it fail-soft, with anything past the timeout stopped and reported rather than silently abandoned.
- **Structured JSONL logging** — one event per line, one file per day, mutex-serialized so parallel jobs can't corrupt it, with secret-shaped parameter names redacted before they touch disk. Logging can never throw; observability must not break the work it observes.
- **The relay** — tooling for the lifecycle itself: skill scaffolding, gate checklists, and provenance recording that mechanically refuses a graduation without eval evidence.
- **Self-installing discovery** — `Update-TINAUserGuidance` writes a managed block into `~/.claude/CLAUDE.md` so any Claude Code session on the machine knows TINA exists, how to invoke it, and which capabilities have graduated. Idempotent, and it preserves anything you've written there yourself.

Currently **14 public functions**, 58 passing Pester tests, and zero graduated capabilities — this scaffold is where you start, not where the last person finished.

## Quickstart

```powershell
Import-Module ./TINA/TINA.psm1 -Force
Get-TINAInfo                                    # orientation: version, paths, function inventory

# Run a CLI tool with capture, timeout, and retry — fail-soft by default
$r = Invoke-TINAProcess gh @('pr', 'list', '--json', 'number')
$r.Succeeded; $r.StdOut

# Sequence work that shouldn't all die because one step failed
Invoke-TINAPipeline -Name 'checks' -Step @(
    @{ Name = 'tests'; FilePath = 'pwsh'; ArgumentList = '-NoProfile','-Command','Invoke-Pester'; Critical = $true }
    @{ Name = 'fetch'; FilePath = 'git';  ArgumentList = 'fetch','--tags'; RetryCount = 2 }
) | Format-TINAPipelineReport

# Read back what happened, as objects
Get-TINALog -Status failed
```

**Requires PowerShell 7+** (`pwsh`) — no Windows PowerShell 5.1 shims. Pester 5+ to run the tests.

### No PowerShell? Python / bash

`TINA/tina.py` is a stdlib-only Python 3.10+ port with the same behaviour and log file format. `bin/tina` is its bash front door:

```bash
bin/tina run --timeout 60 --retry 2 -- gh pr list --json number   # replays output, returns exit code, logged
bin/tina pipeline steps.json                                       # fail-soft ordered steps (JSON spec)
bin/tina log --status failed
bin/tina adhoc find "dedupe photos"                                # stage 0: search kept ad hoc scripts first
python3 -m unittest discover -s tests/python -t tests/python       # the port's test suite
```

```python
import sys; sys.path.insert(0, 'TINA'); import tina
r = tina.invoke_process('git', ['--version']); r.succeeded, r.stdout
```

The Python port also adds a **Stage 0, the ad hoc script store**: scripts run with `tina adhoc run` are kept with their intent and keywords in `~/.tina`, so a later session can find and reuse them, and reuse across sessions is counted rather than remembered.

**→ [PYTHON.md](PYTHON.md)** has the full name map, examples, the script store, and where the port differs.

> **Driving TINA from Claude Code?** The agent's PowerShell tool runs Windows PowerShell **5.1**, so a direct `Import-Module` is rejected by the `#Requires -Version 7.0` guard. Route through `pwsh` — `& pwsh -NoProfile -ExecutionPolicy Bypass -File <script.ps1>` is the reliable form. Details in [USER-GUIDE.md §2.1](USER-GUIDE.md). Without `pwsh`, use the Python/bash port below; the auto-loaded [`CLAUDE.md`](CLAUDE.md) points sessions at it.

**→ Full walkthrough: [USER-GUIDE.md](USER-GUIDE.md)**

## Documentation

| Document | What it holds |
|---|---|
| **[USER-GUIDE.md](USER-GUIDE.md)** | The tutorial. Setup, every layer with worked examples, the relay procedure, house conventions, and the function reference. **Start here.** |
| [relay/RELAY.md](relay/RELAY.md) | The lifecycle graduation procedure, step by step, plus the two gate checklists. |
| `Get-Help <function> -Full` | Per-function detail, always current with the code. |

## Repository layout

```
TINA-public/
├── TINA/
│   ├── TINA.psm1              # the module — all public functions
│   ├── tina.py                # stdlib-only Python port of the same module
│   ├── logs/                  # structured JSONL logs (gitignored; runtime state)
│   └── skills-source/         # provenance: what was baked, from where, on what evidence (starts empty)
├── relay/
│   ├── RELAY.md               # lifecycle graduation procedure
│   ├── checklists/            # the two gate checklists
│   ├── templates/             # SKILL.md scaffold template
│   ├── candidates/            # skills working toward graduation, with eval evidence (starts empty)
│   ├── staging/               # skills mid-formalization (starts empty)
│   └── tooling/eval-win/      # Windows-adapted eval harness
├── bin/tina                   # bash front door to tina.py
├── tests/                     # Pester suite (tests/python/: the Python port's unittest suite)
├── CLAUDE.md                  # auto-loaded agent instructions (invocation rules, conventions)
├── USER-GUIDE.md
└── PYTHON.md                  # Python/bash usage of the same toolbox
```

## Is it actually used?

TINA's design rests on an agent reaching for its functions by default. That's a claim about behaviour, so it was measured rather than asserted — by running fresh headless Claude Code sessions against a task TINA was built for and counting what they actually executed.

| Repo configuration | Sessions using TINA | Hand-rolled `Stopwatch`/`$LASTEXITCODE` | Shell calls |
|---|---|---|---|
| No agent-facing setup | **0 / 2** | yes, extensively | 17, 19 |
| With `CLAUDE.md` + `pwsh` invocation rules | **3 / 3** | **none** | 5, 3, 3 |

Unprepared, sessions re-derived TINA by hand — timing, exit codes, stderr capture — while sitting in the directory that contained the one-call version. Prepared, they call `Invoke-TINAPipeline` and the work collapses to three shell calls with a logged, retrying, structured result.

The honest reading: **TINA is reachable when a project is set up for it, and invisible when it isn't.** Discovery is infrastructure you build, not a property the module has on its own. The 5.1-vs-7.0 invocation wall (see the Quickstart note) was one concrete mechanism behind this; details in [USER-GUIDE.md §2.1](USER-GUIDE.md).

## Status

**Version 0.1.0** — the clean scaffold: bootstrap infrastructure only (process execution, pipelines, parallel jobs, structured logging, and the relay lifecycle tooling itself), with no graduated capabilities yet. Every function in this module has already been through its own build and the test suite is green, but the interesting part of this system — what it grows into — hasn't happened yet in this copy. That's the point: it's yours to grow.

---

## 📚 Citation

### Academic Citation

If you use this codebase in your research or project, please cite:

```bibtex
@software{tina_there_is_no_app,
  title = {TINA: There Is No App — a PowerShell module that accumulates capability through an evidence-gated skill relay},
  author = {Drift Johnson},
  year = {2026},
  url = {https://github.com/MushroomFleet/tina-public},
  version = {0.1.0}
}
```

### Donate:

[![Ko-Fi](https://cdn.ko-fi.com/cdn/kofi3.png?v=3)](https://ko-fi.com/driftjohnson)
