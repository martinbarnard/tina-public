# TINA without PowerShell — the Python / bash port

`TINA/tina.py` is a single-file, **stdlib-only** port of `TINA/TINA.psm1` for
machines without `pwsh`. It needs Python 3.10+ and nothing else. Use it from
Python as a library, or from bash through `bin/tina`.

The behaviour matches the PowerShell module: the same fail-soft result
objects, retry and backoff, process-tree kill on timeout, and critical-step
abort. It writes the same JSONL log schema to the same `TINA/logs/` folder,
manages the same `~/.claude/CLAUDE.md` block, and follows the same relay
lifecycle. [USER-GUIDE.md](USER-GUIDE.md) is still the reference for *why*
things work the way they do. This page covers *how* to use them without
PowerShell.

## Name map

| PowerShell | Python | bash (`bin/tina …`) |
|---|---|---|
| `Get-TINAInfo` | `get_info()` | `info` |
| `Invoke-TINAProcess` | `invoke_process(file, args, …)` | `run [--timeout N --retry N --ok-codes 0,1 --cwd D --json] -- CMD…` |
| `Invoke-TINAPipeline` | `invoke_pipeline(steps, name=)` | `pipeline SPEC.json [--name N --json]` |
| `Format-TINAPipelineReport` | `format_pipeline_report(report)` | (default `pipeline` output) |
| `Start-TINAJob` / `Wait-TINAJob` | `start_job(name, fn, args=)` / `wait_jobs(jobs, all_jobs=, timeout_seconds=, keep=)` | `parallel SPEC.json [--timeout N --json]` |
| `Write-TINALog` / `Get-TINALog` | `write_log(...)` / `get_log(date=, function=, status=, last=)` | `log [--date --function --status --last]` |
| `Get/Set-TINALogRoot` | `get_log_root()` / `set_log_root(path)` | — |
| `New-TINASkillScaffold` | `new_skill_scaffold(name, script, description)` | `scaffold NAME SCRIPT DESCRIPTION` |
| `Register-TINABakedFunction` | `register_baked_function(fn, skill, evidence, notes=)` | `register FN SKILL EVIDENCE [--notes]` |
| `Get-TINAProvenance` | `get_provenance()` | `provenance` |
| `Update-TINAUserGuidance` | `update_user_guidance(path=, preview=)` | `guidance [--path P] [--preview]` |
| — (Python only) | `invoke_adhoc_script(script, intent, args, keywords=, interpreter=)` | `adhoc run SCRIPT --intent I [--keywords a,b,c] -- ARGS` |
| — (Python only) | `save_adhoc_script(path, intent, keywords=)` | `adhoc save SCRIPT --intent I [--keywords]` |
| — (Python only) | `find_adhoc_scripts(query, limit=)` | `adhoc find QUERY…` |
| — (Python only) | `get_adhoc_script(ref)` | `adhoc show HASH` |
| — (Python only) | `get_adhoc_candidates(min_sessions=, min_uses=)` | `adhoc candidates` |
| — (Python only) | `set_adhoc_superseded(ref, by)` | `adhoc supersede HASH BY` / `--clear` |

Parameters are snake_case versions of the PowerShell ones (`-RetryCount` is
`retry_count`, and so on). Result objects are dataclasses with snake_case
fields (`r.succeeded`, `r.exit_code`, `r.stdout`). Fail-fast cases raise
`tina.TINAError`, and malformed arguments raise `ValueError`. Every function
has a full docstring: run `python3 -c "import sys; sys.path.insert(0,'TINA'); import tina; help(tina.invoke_process)"`.

## From Python

```python
import sys; sys.path.insert(0, '/abs/path/to/tina-public/TINA')
import tina

r = tina.invoke_process('git', ['--version'])
r.succeeded, r.exit_code, r.stdout, r.attempts, r.duration_ms

tina.invoke_process('docker', ['pull', 'alpine'], retry_count=3, retry_delay_seconds=5)
tina.invoke_process('rg', ['needle', '.'], success_exit_codes=[0, 1])

report = tina.invoke_pipeline(name='release-prep', steps=[
    {'name': 'tests', 'file_path': 'python3', 'argument_list': ['-m', 'unittest'], 'critical': True},
    {'name': 'fetch-tags', 'file_path': 'git', 'argument_list': ['fetch', '--tags'], 'retry_count': 2},
    {'name': 'changelog', 'run': lambda: tina.invoke_process('git', ['log', '--oneline', '-20']).stdout},
    {'name': 'publish', 'file_path': './publish.sh', 'skip': True},
])
print(tina.format_pipeline_report(report))

jobs = [tina.start_job(f'fetch-{p}', tina.invoke_process, args=('git', ['-C', p, 'fetch', '--all']))
        for p in ('/src/web', '/src/api')]
done = tina.wait_jobs(jobs, timeout_seconds=300)
[(j.name, j.status, j.output.succeeded if j.output else None) for j in done.jobs]

tina.get_log(status='failed')
```

## From bash

```bash
export PATH="/abs/path/to/tina-public/bin:$PATH"

tina run -- git status                 # replays the child's stdout/stderr, returns its exit code
tina run --timeout 30 --retry 2 -- gh pr list --json number
tina run --json -- docker pull alpine  # full result object as JSON
#   exit codes: 0 if the child's code is in --ok-codes, else the child's own;
#   124 on timeout; 127 if the executable is missing; 128+N if killed by
#   signal N; 2 for usage errors (bad spec, missing --cwd, invalid --timeout)

cat > steps.json <<'JSON'
[
  {"name": "tests", "cmd": ["python3", "-m", "unittest"], "critical": true},
  {"name": "fetch", "cmd": ["git", "fetch", "--tags"], "retry_count": 2},
  {"name": "notes", "cmd": "git log --oneline -5 | tee notes.txt"}
]
JSON
tina pipeline steps.json --name checks   # exit 0 when no step failed

echo '[{"name":"web","cmd":["git","-C","/src/web","fetch"]},
       {"name":"api","cmd":["git","-C","/src/api","fetch"]}]' | tina parallel - --timeout 300

tina log --status failed --last 10 | jq .
```

In a spec, `cmd` is either an argv list, which runs with no shell and no
re-quoting, or a string, which runs through `sh -c`. Optional keys for
pipeline steps are `critical`, `skip`, `retry_count`, `retry_delay_seconds`,
`timeout_seconds` and `success_exit_codes`. Parallel jobs take
`timeout_seconds` and `success_exit_codes`. Pass `-` as the spec to read it
from stdin.

`tina run` captures the child's output and replays it after the child exits.
The output is decoded as UTF-8, and undecodable bytes become U+FFFD. Nothing
streams while the command runs, and stdout and stderr arrive as two separate
blocks. For binary output or live progress, call the tool directly, or read
`--json`.

## The ad hoc script store (lifecycle Stage 0)

The relay starts at Stage 1, an ad hoc script that "has worked more than
once". Without a record, that rests on an agent remembering an earlier
session, and the script itself is gone with the scratchpad. The store keeps
every ad hoc script an agent runs through it, with the intent behind it, so
reuse is found and counted instead of remembered.

```bash
tina adhoc find "convert gpx to geojson"            # before writing anything new
tina adhoc show 3f9a1c2b7d10                        # read a hit: record, uses, code
tina adhoc run 3f9a1c2b7d10 -- track.gpx            # reuse it (hash or 6+ char prefix)
tina adhoc run conv.py --intent "convert GPX tracks to GeoJSON" \
    --keywords gpx,geojson,convert -- track.gpx     # a new script: run, then kept
tina adhoc candidates                               # reused across sessions: offer the relay
tina adhoc supersede 3f9a1c2b7d10 tina.convert_gpx  # it graduated, or was replaced
```

**The order an agent should follow** (the guidance block says the same):
a graduated capability or installed skill first, then `tina adhoc find`,
and only then a new script. `find` enforces the first step itself:

1. **TINA functions and installed skills** (`~/.claude/skills/*/SKILL.md`;
   plugin skills are not indexed) that match 60%+ of the query's words, up
   to 3, marked "consider". Each goes ahead of every script it matches at
   least as well as, so a strong script still beats a loose function match.
2. **Stored scripts**, ranked keyword-first: query terms are matched against
   each script's keywords with light stemming and prefix matching
   (`renaming` meets `rename`), ranked by hits. SQLite FTS5 (bm25, Porter
   stemming) over every intent recorded for the script fills in the rest;
   ties go to the more-used script.
3. **Superseded scripts** last, with what replaced them.

Synonyms do not match (`duplicate` will not find `dedupe`), so try a second
phrasing. A vector tier (for example fastembed plus sqlite-vec, as an
optional extra) can be added later as one more table keyed by hash, with no
migration.

- **Where it lives.** `~/.tina/` (or `$TINA_HOME`), created `0700`. The
  code goes in `scripts/adhoc/<sha256>.<ext>`, and the index is the SQLite
  file `tina.db`; both are `0600`. Scripts are content-addressed, so an
  identical script is stored once. The index records file names relative to
  the store, so the store can be moved. Nothing is ever deleted.
- **What is recorded.** Per script: language, first intent, keywords,
  source path, superseded_by. Per use (`runs` table): kind (`save`/`run`),
  time, that use's intent, project (enclosing git work tree), session
  (`$TINA_SESSION_ID`, else Claude Code's `$CLAUDE_CODE_SESSION_ID`), the
  arguments (secret-masked), exit code and duration.
- **Keywords are the search handle.** Pass 3–6 words a later agent would
  search for, reusing ones `find` shows so the vocabulary converges. A
  script carries at most 6; keywords an agent gives displace ones derived
  from the intent. With none given, up to 4 come from the intent.
  Two-letter words (`db`, `s3`, `pr`) count.
- **Running.** By path: the *original* file runs, then it is stored. By
  hash: the stored copy runs, found on disk without the database. The
  interpreter is `--interpreter`, else the shebang (including `env -S` and
  `env -i` forms), else the extension (`.py` → `python3`, `.sh` → `bash`,
  …). Exit codes are as for `tina run` (and never 0 for a failure); script
  arguments go after `--`, even ones that look like tina's own options.
- **Capture never delays or breaks the run.** The script runs first; the
  store is written afterwards, in one transaction. A locked, read-only or
  broken store comes back as `capture_error` next to the real result.
  Writers take the lock up front (`BEGIN IMMEDIATE`), so parallel runs of
  the same new script are all recorded; masking and hashing happen before
  the lock is taken. The lock wait is `$TINA_DB_TIMEOUT` seconds (default
  10); the lookup before a run by hash waits at most 0.25 s. `find`, `show`
  and `candidates` open the store read-only.
- **Secrets.** Secret-shaped values are masked in the stored copy, the
  intent and the recorded arguments (and, through the same patterns, in
  every `invoke_process` log line):
  - well-known formats anywhere: `ghp_…`, `github_pat_…`, `glpat-…`,
    `sk-…`, `sk-ant-…`, `xox?-…`, `AKIA…`/`ASIA…`, `AIza…`, `hf_…`,
    `npm_…`, JWTs;
  - quoted literals given to a name whose *last* part is a secret word
    (`GITHUB_TOKEN`, `db_pass`, `client_secret`, `MYSQL_PWD`,
    `os.environ['X_TOKEN'] = '…'`);
  - bare values (`export X_TOKEN=…`, `X_TOKEN=… ./run.sh`, `token: …`),
    read according to what runs the file: its shebang, else its extension.
    `--interpreter` can only make masking stricter, never weaker.
    Launchers (`env`, `sudo`, `timeout 10`, `nice -n 5`, `poetry run`, …)
    are looked past to the program that really runs the file; if none is
    named, the file is data. `uv run --script` runs the file as Python:
    - **data** (`.env`, YAML, config, `.txt`, `.json`, `.netrc`, and
      anything unrecognised): the whole value is masked, separators and all;
    - **shell** (bash, sh, dash, ksh, fish, …): `NAME=` values up to a real
      command separator (whitespace, `; `, `&&`, `||`, `| `), so
      `PASSWORD=x; ./run.sh` keeps its second command, plus `name: value`
      lines such as heredoc YAML;
    - **code** (python, pypy, node, ruby, …, or `.py`, `.js`, `.rb`): left
      alone, because `token=token,` is a keyword argument.
      Deny-by-default: unknown means data, so an extensionless file run
      with `--interpreter python3` is over-masked (the safe direction);
  - `Authorization: Bearer …`, URL passwords, PEM and PGP private keys.

  Names that merely contain a secret word are left alone (`TOKEN_URL`,
  `MAX_TOKENS`, `tokenizer_name`, `CREDENTIALS_FILE`), as are references and
  templates (`$VAR`, `${VAR}`, `{token}`, URLs), config literals (`true`,
  `null`, `none`, …) and Python keyword arguments (`token=token,`). The
  cost of that: a literal secret that starts with `$` is not masked. A
  stored copy that had a secret masked warns when it is run by hash. This is
  defence in depth: keep secrets out of scripts.
- **Candidates.** A script qualifies when it was used (saved, or run
  successfully) in 2+ distinct named sessions, or 3+ times in all.
  Near-duplicates count together: scripts whose keyword sets largely agree
  (2+ shared terms, Jaccard ≥ 0.4) form a family, so the same idea
  rewritten in several sessions qualifies although every copy has a
  different hash. Each family is listed once, and a family of 3+ is flagged
  to be consolidated into one generic script. Scripts that never succeeded,
  and superseded scripts, never qualify. A candidate is a prompt to offer
  Stage 1 → 2 (`tina scaffold`), not a graduation.
- **Superseded.** When a script graduates, or a better one replaces it,
  `tina adhoc supersede HASH BY` (BY is `tina.<fn>`, `skill:<name>` or a
  hash) moves it to the bottom of `find`, makes it warn when run, and drops
  it from candidates.
- **Not in the PowerShell module.** These six functions are Stage 0
  infrastructure, so they have no provenance record; `get_provenance`
  audits only baked functions.

## Where the port differs, and why

- **Jobs are processes, not threads.** `Wait-TINAJob` *stops* jobs that
  outlive the deadline, and Python threads cannot be stopped. So
  `start_job` runs each job in its own process and process group, and
  timeouts really do kill it. `timeout_seconds` is one total deadline across
  all the jobs waited on, the same as the PowerShell module.
  - On Linux, jobs start with `fork`. Lambdas and closures work, and the job
    sees a copy of the parent's state, including the log root.
  - On macOS and Windows, `spawn` is used instead, following each platform's
    own default, so the callable and its arguments must be picklable
    (module-level functions).
  - The return value must always be picklable. `duration_ms` is measured
    inside the job.
- **How a job is stopped.** It gets SIGTERM to its process group, which the
  job turns into `SystemExit`. An `invoke_process` call running inside the
  job therefore kills its own child tree on the way out. That matters
  because `invoke_process` children run in a separate group, which a
  group-kill alone would not reach. Whatever is left 1 s later gets SIGKILL.
  A job that ignores `SystemExit` or blocks it can still leave such children
  behind. `tina parallel` additionally caps each job's own timeout at the
  overall deadline.
- **Jobs cannot start jobs.** They are daemonic processes.
- **The job table is TINA-only.** `wait_jobs(all_jobs=True)` collects
  exactly the jobs `start_job` created. Unlike PowerShell's `Get-Job`, no
  foreign jobs are ever visible to it.
- **Log lock.** The Windows named mutex becomes an exclusive `flock` on
  `TINA/logs/.tina-log.lock` (gitignored), plus an in-process lock, with the
  same 5 s give-up.
- **Log content.** The file layout and top-level keys are the same
  (`timestamp`, `function`, `status`, `parameters`, `duration_ms`, `error`,
  `data`), so `get_log` and `Get-TINALog` can read each other's files. The
  values differ in three ways:
  - `function` carries the Python name (`invoke_process`).
  - Keys inside `parameters` are snake_case (`file_path`, `retry_count`…).
  - Timestamps have 6 fractional digits rather than .NET's 7.

  Filter on the names the writing port uses.
- **The managed CLAUDE.md block.** It now tells sessions to use Python or
  bash rather than routing through `pwsh`. It keeps the same markers, so
  whichever port ran last owns the one block. Line endings outside the block
  are preserved, and the file is replaced atomically.
- **Secrets in arguments are masked in the log.** This is an improvement the
  PowerShell module does not have yet. Both ports redact parameters whose
  *names* look secret, but only the Python port also masks secret-shaped
  *values* inside the logged command line. It masks:
  - the value after `--token`/`--password`-style flags;
  - secret-named `key=value` pairs;
  - `Authorization:` header values and `Bearer`/`Basic`/`token` schemes;
  - `user:pass@` in URLs.

  The process itself still gets the real arguments. Over-masking (for
  example git's `--author`) is the accepted cost. Log files are created
  `0600`. This is defence in depth, not a secrets feature: still keep
  credentials out of arguments where the tool allows it.
- **The ad hoc script store is Python-only.** See the section above.
- **Arguments.** A plain string for `argument_list` or `success_exit_codes`
  becomes a one-element list, the way PowerShell's `[string[]]` and
  `[int[]]` coerce a scalar.

## Conventions for baking a function into `tina.py`

These are §9 of the user guide, translated:

- Use a `verb_noun` snake_case name that keeps the PowerShell verb vocabulary
  (`invoke_`, `get_`, `new_`, `register_`…). Private helpers start with `_`.
- Write a docstring with a summary, a description, `Args:` for every
  parameter, and at least one `Example:`. The scaffold test enforces the
  docstring and the example.
- Follow the logging contract: `started`, then one terminal
  `succeeded`/`failed` with `duration_ms`, plus `retried` per retry. Pure
  getters are exempt.
- Return a fail-soft dataclass result. Any fail-fast case raises `TINAError`
  and must be documented in the docstring.
- Don't add `api_key`-style parameters.
- Add the name to `__all__`. That list is the export list, and
  `register_baked_function` checks it.
- Add `unittest` coverage under `tests/python/` that goes through
  `TinaTestCase`, which redirects logs into a temp dir. Keep the suite green:

```bash
python3 -m unittest discover -s tests/python -t tests/python
```
