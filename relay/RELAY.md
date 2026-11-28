# The TINA Relay — Lifecycle Graduation Procedure

This file is the operating procedure for growing TINA's capability set.
Claude Code follows it verbatim; deviations get written back here.

> **No PowerShell?** Every step has a Python/bash equivalent in
> `TINA/tina.py` (`bin/tina scaffold`, `bin/tina register`, `bin/tina provenance`);
> bake into `tina.py` following the conventions in `PYTHON.md`. Stage 1 scripts
> may be Python or bash, not only PowerShell. See `PYTHON.md` for the name map.

## Lifecycle Stage 0: keep every ad hoc script (Python port)

Before writing a throwaway script, search for one: `tina adhoc find "<what
it must do>"`, and reuse a hit with `tina adhoc run <hash> -- ARGS`. Run a
new script as `tina adhoc run script.py --intent "<one line>" --keywords
k1,k2,k3 -- ARGS` so it is kept with its intent and its reuse is counted.
`tina adhoc candidates` lists scripts used across sessions (or by a family of
near-duplicates): those are the Stage 1 → 2 trigger below, backed by a
record instead of memory. When a script graduates (Stage 2 skill or Stage 3
function), mark it so it stops competing with what replaced it:
`tina adhoc supersede <hash> skill:<name>` or `tina.<function>`. A family of
3+ near-duplicates is flagged for consolidation: make one generic script
before scaffolding. Details: `PYTHON.md`, "The ad hoc script store".

## Lifecycle Stage 1 → 2: Script becomes Skill

Trigger: an ad hoc PowerShell script has demonstrably solved its task at
least once in a live session — and looks reusable. (One-offs stay disposable.
Claude Code proactively suggests graduation after a script works more than
once.)

1. Complete `checklists/lifecycle-stage1-to-2.md`. Any unchecked box → stop.
2. Scaffold: `New-TINASkillScaffold -SkillName <name> -ScriptPath <script> -Description '<one-liner>'`
   → creates `relay/staging/<name>/` with SKILL.md + scripts/.
3. Hand the staged folder to skill-creator to formalize: refine SKILL.md
   triggers/instructions, add references, author eval/test cases.
4. Install the skill and use it. It is now lifecycle Stage 2: proven enough
   to exist, not yet proven enough to bake.

## Lifecycle Stage 2 → 3: Skill becomes Module Function

Trigger: the skill has passed **skill-creator's formal eval/test-case loop**
(`run_loop.py` / `run_eval.py`, train/test split, trigger-rate scoring).
This gate is mandatory. Informal success streaks do not count.

1. Run the eval loop; keep its output artifacts (scores/report) on disk.
2. Complete `checklists/lifecycle-stage2-to-3.md`. Any unchecked box → stop.
3. Bake: port the skill's core logic into `TINA/TINA.psm1` following every convention in `USER-GUIDE.md` §9: approved
   Verb-Noun + TINA prefix, full comment-based help, Write-TINALog contract,
   fail-soft result object, Pester tests added under `tests/`.
4. Register provenance:
   `Register-TINABakedFunction -FunctionName <fn> -SkillPath <skill-folder> -EvalEvidencePath <eval-output> -Notes '<why>'`
   This throws unless the function exists AND the evidence exists — by design.
5. The skill remains installed as the documented entry point; routine
   invocation now goes through the module function.

### Eval-gate caveat: first-tool strictness

The scorer in `tooling/eval-win/run_eval_win.py` counts a trigger only when the
**first** tool_use of the run is `Skill` or `Read` naming the skill. Any other
first tool scores an immediate no-trigger. That strictness is inherited from
upstream and is deliberate — but it means the gate measures "reached for the
skill *first*", not "used the skill".

So a harness change that makes the top-level model open with something else —
`Agent` delegation, a survey `Grep`, a `TodoWrite` — reads as a false negative
rather than as a broken run. If trigger rates drop across a Claude Code version
bump without the SKILL.md having changed, check the first tool_use in the run
logs before touching the description. (Subagent *depth* limits are not a factor:
each eval worker shells out to its own `claude -p` process, so every eval
session is depth 0.)

### Eval-gate caveat: the working directory biases discovery queries

The harness runs every `claude -p` with `cwd` set to the project root of the
repo under test. When that repo *contains* the thing the skill talks about —
a template library, a config folder, the skill's own files — then queries
shaped like "list the X" or "is Y available" have a cheaper answer available
than invoking a skill: just look at the filesystem. The model takes it, and the
first tool is `Glob` or `Bash`, which scores as no-trigger.

Watch for it on any skill whose repo *contains* the thing it talks about — a
template library, a config folder, its own reference files. A query shaped
like "list the X" or "is Y available" has a cheaper answer sitting in the
filesystem than invoking the skill, and a model that takes it opens with
`Bash`/`Glob`, which scores as no-trigger even though it correctly identified
the right skill. It won't surface on a skill where every query is "go do this
expensive thing" — nothing answerable by looking around.

**It is a headwind, not a ceiling — this was got wrong once, so read on.**
After iteration 1 both cases were written off here as unfixable harness
artifacts, with a predicted ceiling of 18/20 and a warning that chasing them
would overfit. Iteration 2 changed the description without targeting either
case, and **both went 0/3 → 3/3**. A description decisive enough about what
the skill *is* ("this skill only submits generation jobs and retrieves the
resulting images") gets the model to commit to invoking instead of looking
around first, even when the filesystem answer is sitting right there.

**Consequence:** a `Glob`/`Bash` first tool on a discovery-shaped query is
evidence the description is not yet decisive — not proof the case is
unscorable. Diagnose the first tool before editing, then still try the edit.
Only conclude "harness artifact" after a sharper description has failed to
move it, and record which description was tried.

### ⚠️ Eval runs are not dry runs — a triggered session DOES THE WORK

The harness measures whether a skill triggers, but nothing stops a session that
triggered from carrying on and executing it. Each `claude -p` is a real agent
with real tools.

A skill that generates media, calls a paid API, or edits files can do all of
that for real during a trigger-rate eval loop, purely as a side effect of the
model correctly choosing to invoke it. A loop of 20 queries × 3 runs is 60
chances for a triggered session to spend real money, real GPU time, or real
file writes — none of it something the eval was actually trying to test.

Before running a loop against a skill with side effects:

- Know what a triggered session can spend, delete, publish, or overwrite.
- Prefer a skill whose entry point previews by default (`-DryRun`,
  preview-before-spend) so a stray invocation is cheap — a property worth
  designing in from the start, not just good manners.
- Gitignore the skill's output paths *before* the loop, or expect artefacts in
  `git status` afterwards.
- Check the logs after each iteration for work you did not ask for.

## Candidate tracking

A skill that is already at lifecycle Stage 2 (formalized and installed, possibly
long before TINA existed) but has not yet cleared the 2→3 eval gate gets a folder
under `relay/candidates/<skill-name>/` holding a `CANDIDATE.md` (lifecycle
position, retroactive 1→2 checklist, blockers, bake sketch) and any pre-authored
eval cases. `relay/staging/` remains reserved for 1→2 scaffolds in progress.

## Auditing

`Get-TINAProvenance` lists every baked function with its source skill, eval
evidence, and bake commits. If a function has no provenance record, it is
bootstrap infrastructure (the scaffold this repo started from) — anything
else without a record is a lifecycle violation to investigate.
