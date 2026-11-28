#!/usr/bin/env python3
"""TINA — There Is No App (Python port).

Single-file, stdlib-only Python 3.10+ port of TINA/TINA.psm1, for machines
without PowerShell. Same behaviour, same JSONL log schema, same relay
lifecycle. Use it as a library (``import tina``) or from bash through the CLI
(``bin/tina`` or ``python3 TINA/tina.py``).

See USER-GUIDE.md for how to use TINA and relay/RELAY.md for how new
functions get added. Functions accumulate here via the lifecycle: ad hoc
script -> skill -> baked function. Do not add functions that skipped the
lifecycle, except the bootstrap infrastructure this scaffold already
contains.

PowerShell -> Python name map (the PowerShell module is kept alongside):

    Get-TINAInfo                 get_info
    Get-TINALogRoot              get_log_root
    Set-TINALogRoot              set_log_root
    Write-TINALog                write_log
    Get-TINALog                  get_log
    Invoke-TINAProcess           invoke_process
    Invoke-TINAPipeline          invoke_pipeline
    Format-TINAPipelineReport    format_pipeline_report
    Start-TINAJob                start_job
    Wait-TINAJob                 wait_jobs
    New-TINASkillScaffold        new_skill_scaffold
    Register-TINABakedFunction   register_baked_function
    Get-TINAProvenance           get_provenance
    Update-TINAUserGuidance      update_user_guidance

Python-port-only additions (lifecycle Stage 0, the ad hoc script store):
save_adhoc_script, invoke_adhoc_script, find_adhoc_scripts, get_adhoc_script,
get_adhoc_candidates, set_adhoc_superseded. See PYTHON.md.

Every public function has a full docstring: ``help(tina.invoke_process)``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import multiprocessing
import multiprocessing.connection
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import warnings
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date as _date
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

try:  # POSIX cross-process lock
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:  # Windows cross-process lock
    import msvcrt
except ImportError:
    msvcrt = None

__all__ = [
    'get_info',
    'write_log',
    'get_log',
    'get_log_root',
    'set_log_root',
    'invoke_process',
    'invoke_pipeline',
    'format_pipeline_report',
    'start_job',
    'wait_jobs',
    'new_skill_scaffold',
    'register_baked_function',
    'get_provenance',
    'update_user_guidance',
    'save_adhoc_script',
    'invoke_adhoc_script',
    'find_adhoc_scripts',
    'get_adhoc_script',
    'get_adhoc_candidates',
    'set_adhoc_superseded',
]

# ============================================================================
# Module state
# ============================================================================

VERSION = '0.1.0'
MODULE_ROOT = Path(__file__).resolve().parent
_log_root: Path = MODULE_ROOT / 'logs'

for _d in (_log_root, MODULE_ROOT / 'skills-source'):
    _d.mkdir(parents=True, exist_ok=True)

STATUSES = ('started', 'succeeded', 'failed', 'retried', 'skipped')


class TINAError(Exception):
    """Raised by TINA's documented fail-fast exceptions."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    # ISO-8601 UTC, ...THH:MM:SS.ffffffZ. (.NET's 'o' has 7 fractional
    # digits; Python has microseconds, so 6. Both parse as the same instant.)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


# ============================================================================
# Introspection
# ============================================================================

def get_info() -> dict:
    """Return a structured snapshot of the TINA module.

    The orientation call for a fresh session: version, module root, current
    log root, and the exported function inventory. Pure getter — writes no
    log events.

    Example:
        >>> tina.get_info()['exported_functions']
    """
    return {
        'version': VERSION,
        'module_root': str(MODULE_ROOT),
        'log_root': str(_log_root),
        'exported_functions': sorted(__all__),
    }


# ============================================================================
# Logging
# ============================================================================

_SECRET_PATTERN = re.compile(
    r'(?i)(token|secret|password|passwd|pwd|api[-_]?key|credential|bearer|auth)')
_MAX_PARAM_LEN = 500
_LOCK_FILE = '.tina-log.lock'
_log_thread_lock = threading.Lock()


def get_log_root() -> str:
    """Return the directory TINA writes JSONL logs to.

    Example:
        >>> tina.get_log_root()
    """
    return str(_log_root)


def set_log_root(path: str | os.PathLike) -> str:
    """Redirect TINA logging to a different directory.

    Creates the directory if needed. Used by tests to log into a temp
    directory, and available if logs ever need to live elsewhere.

    Args:
        path: Target directory for JSONL log files.

    Returns:
        The resolved log root.

    Example:
        >>> tina.set_log_root(tmpdir)
    """
    global _log_root
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    _log_root = p.resolve()
    return str(_log_root)


def _sanitize(parameters: dict) -> dict:
    """Private. Redact secret-shaped keys, stringify and truncate values."""
    out: dict[str, str] = {}
    for key, value in parameters.items():
        key = str(key)
        if _SECRET_PATTERN.search(key):
            out[key] = '[REDACTED]'
            continue
        if value is None:
            text = ''
        elif isinstance(value, str):
            text = value
        elif isinstance(value, (dict, list, tuple)):
            text = json.dumps(value, separators=(',', ':'), default=str, ensure_ascii=False)
        else:
            text = str(value)
        if len(text) > _MAX_PARAM_LEN:
            text = text[:_MAX_PARAM_LEN] + '…[truncated]'
        out[key] = text
    return out


_REDACTED = '[REDACTED]'
# Well-known credential formats, masked wherever they appear (log arguments,
# stored ad hoc scripts, intents).
_TOKEN_FORMATS = re.compile(
    r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,}'
    r'|sk-ant-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}'
    r'|(?:sk|rk)_live_[A-Za-z0-9]{16,}|hf_[A-Za-z0-9]{30,}|npm_[A-Za-z0-9]{30,}'
    r'|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}'
    r'|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})')
# user:password@ in a URL. The scheme is bounded ({0,30}) and starts at a word
# boundary so a long line cannot make it backtrack quadratically.
_URL_PASSWORD = re.compile(
    r'\b([A-Za-z][A-Za-z0-9+.-]{0,30}://)([^/\s@:"\']{1,256}):([^/\s@"\']{1,256})@')
_KV_ARG = re.compile(r'^(-{0,2}[A-Za-z0-9_.-]+)=(.*)$', re.DOTALL)
_ARG_VALUE_PATTERNS = (
    # Authorization-style headers: "Authorization: Bearer x", "X-Api-Key: x"
    (re.compile(r'(?i)\b((?:proxy-)?authorization|x-api-key|api-key|private-token)\s*:\s*\S.*'),
     lambda m: f'{m.group(1)}: {_REDACTED}'),
    # Bare scheme tokens: "Bearer x", "Basic x", "token x"
    (re.compile(r'(?i)\b(bearer|basic|token)\s+\S+'), lambda m: f'{m.group(1)} {_REDACTED}'),
    # URL userinfo: https://user:pass@host
    (re.compile(r'([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@'), lambda m: f'{m.group(1)}{_REDACTED}@'),
)


def _redact_args(args: Sequence[str]) -> list[str]:
    """Private. Mask secret-shaped VALUES inside an argv before it is logged.

    Parameter-name redaction (_sanitize) cannot see a token passed as an
    argument to the orchestrated tool, so this masks: the value after a
    secret-named flag (--token X, --password X), secret-named key=value
    pairs (--api-key=X, GITHUB_TOKEN=X), Authorization-style header values,
    Bearer/Basic/token schemes, userinfo in URLs, and well-known token
    formats anywhere (ghp_…, sk-…, AKIA…, JWTs). Over-redaction (e.g.
    git's --author) is the accepted cost. Only the log is masked; the real
    process gets the real arguments.
    """
    out: list[str] = []
    mask_next = False
    for arg in args:
        if mask_next:
            out.append(_REDACTED)
            mask_next = False
            continue
        kv = _KV_ARG.match(arg)
        if kv and _SECRET_PATTERN.search(kv.group(1)):
            out.append(f'{kv.group(1)}={_REDACTED}')
            continue
        if arg.startswith('-') and not kv and _SECRET_PATTERN.search(arg):
            out.append(arg)
            mask_next = True
            continue
        for pattern, repl in _ARG_VALUE_PATTERNS:
            arg = pattern.sub(repl, arg)
        arg = _TOKEN_FORMATS.sub(_REDACTED, arg)
        out.append(arg)
    return out


def _round_ms(value: float) -> float:
    # Round half away from zero to 2 places, like [math]::Round(x, 2, AwayFromZero).
    return float(Decimal(repr(float(value))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


@contextlib.contextmanager
def _log_lock(root: Path, timeout: float = 5.0):
    """Private. Serialize log writes across threads AND processes.

    Yields True when the lock is held, False when it could not be acquired
    within `timeout` seconds (the caller drops the event).
    """
    deadline = time.monotonic() + timeout
    if not _log_thread_lock.acquire(timeout=timeout):
        yield False
        return
    try:
        if fcntl is None and msvcrt is None:  # pragma: no cover
            yield True
            return
        fd = os.open(root / _LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        got = False
        try:
            while True:
                try:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    else:  # pragma: no cover - Windows
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    got = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.005)
            yield got
        finally:
            if got:
                with contextlib.suppress(OSError):
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    else:  # pragma: no cover - Windows
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            os.close(fd)
    finally:
        _log_thread_lock.release()


def write_log(function: str, status: str, parameters: dict | None = None,
              duration_ms: float | None = None, error_message: str | None = None,
              data: dict | None = None) -> None:
    """Append one structured JSONL event to today's TINA log file.

    The logging backbone of TINA. Serialized across threads (a lock) and
    processes (an exclusive flock on <log_root>/.tina-log.lock). Secret-shaped
    parameter names are redacted before hitting disk. Never raises on write
    failure — logging must not break orchestration; a dropped event becomes
    a warning.

    Event schema (one JSON object per line, file <log_root>/YYYY-MM-DD.jsonl,
    UTC date): timestamp, function, status, and optionally parameters,
    duration_ms, error, data.

    Args:
        function: Name of the TINA function emitting the event.
        status: started | succeeded | failed | retried | skipped.
        parameters: Invocation parameters; sanitized (redacted, stringified,
            truncated to 500 chars) before writing.
        duration_ms: Elapsed milliseconds, for terminal events.
        error_message: Error text, for failed/retried events.
        data: Extra structured fields (exit codes, counts, etc.).

    Raises:
        ValueError: `status` is not one of the five statuses (a programming
            error, not a write failure).

    Example:
        >>> tina.write_log('invoke_process', 'started', parameters={'file_path': 'gh'})
    """
    if status not in STATUSES:
        raise ValueError(f"write_log: status must be one of {STATUSES}, got {status!r}")

    try:
        now = _utcnow()
        event: dict[str, Any] = {'timestamp': _iso(now), 'function': function, 'status': status}
        if parameters is not None:
            event['parameters'] = _sanitize(parameters)
        if duration_ms is not None:
            event['duration_ms'] = _round_ms(duration_ms)
        if error_message:
            event['error'] = error_message
        if data is not None:
            event['data'] = data
        line = json.dumps(event, separators=(',', ':'), default=str, ensure_ascii=False)
        root = _log_root
        root.mkdir(parents=True, exist_ok=True)
        file = root / (now.strftime('%Y-%m-%d') + '.jsonl')
        with _log_lock(root) as acquired:
            if not acquired:
                warnings.warn(f'write_log: could not acquire log lock within 5s; event dropped: {line}')
                return
            # 0600: argv and errors can still carry sensitive text the
            # redaction did not recognise; keep the log owner-readable only.
            fd = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with open(fd, 'a', encoding='utf-8', closefd=True) as fh:
                fh.write(line + '\n')
    except Exception as exc:  # never break the work being observed
        warnings.warn(f'write_log: write failed ({exc}); event dropped.')


def get_log(date: _date | datetime | str | None = None, function: str | None = None,
            status: str | None = None, last: int | None = None) -> list[dict]:
    """Read TINA JSONL log events back as dicts.

    Reads the log file for the given UTC date (default: today) and applies
    optional filters. A missing file yields an empty list. Malformed lines
    are skipped with a warning.

    Args:
        date: UTC date whose log file to read (date, datetime, or
            'YYYY-MM-DD'). Defaults to today.
        function: Only events from this TINA function.
        status: Only events with this status.
        last: Return only the last N matching events.

    Example:
        >>> tina.get_log(function='invoke_process', status='failed', last=10)
    """
    if status is not None and status not in STATUSES:
        raise ValueError(f"get_log: status must be one of {STATUSES}, got {status!r}")
    if date is None:
        day = _utcnow().strftime('%Y-%m-%d')
    elif isinstance(date, str):
        day = date
    else:
        day = date.strftime('%Y-%m-%d')
    file = _log_root / f'{day}.jsonl'
    if not file.exists():
        return []

    events: list[dict] = []
    # split('\n'), NOT splitlines(): JSON keeps U+2028/U+2029/U+0085 raw, and
    # splitlines() would cut an event in two at them.
    with open(file, encoding='utf-8', newline='') as fh:
        raw_lines = fh.read().split('\n')
    for line in (ln.rstrip('\r') for ln in raw_lines):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            warnings.warn(f'get_log: skipping malformed line: {line}')
    if function:
        events = [e for e in events if e.get('function') == function]
    if status:
        events = [e for e in events if e.get('status') == status]
    if last:
        events = events[-last:]
    return events


# ============================================================================
# Process
# ============================================================================

@dataclass
class ProcessResult:
    """Result object of invoke_process (fail-soft: check `succeeded`)."""
    file_path: str
    argument_list: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    succeeded: bool
    attempts: int
    duration_ms: float
    started_at: datetime
    finished_at: datetime


def _as_list(value: Any) -> list:
    """Private. A scalar becomes a one-element list, like PowerShell's [T[]]."""
    if value is None:
        return []
    if isinstance(value, (str, bytes, int)):
        return [value]
    return list(value)


def _kill_tree(proc: subprocess.Popen) -> None:
    """Private. Kill a process and every descendant in its group."""
    try:
        if os.name == 'posix':
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    with contextlib.suppress(Exception):
        proc.kill()


def _run_once(resolved: str, args: Sequence[str], cwd: str | None, timeout: float,
              ok_codes: Sequence[int]) -> dict:
    """Private. One attempt: start, capture, wait, kill the tree on timeout."""
    kwargs: dict[str, Any] = {}
    if os.name == 'posix':
        kwargs['start_new_session'] = True   # own process group -> killpg kills the tree
    else:  # pragma: no cover - Windows
        kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen([resolved, *args], cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding='utf-8',
                            errors='replace', **kwargs)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException as exc:
        if not isinstance(exc, subprocess.TimeoutExpired):
            # Ctrl-C, SIGTERM (raised as SystemExit by TINA's handlers), etc.:
            # the child is in its own session, so nothing else would reach it.
            _kill_tree(proc)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=5)
            raise
        timed_out = True
        _kill_tree(proc)
        try:
            # A descendant that escaped the group could still hold the pipes.
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                with contextlib.suppress(Exception):
                    stream.close()
            proc.wait()
            out, err = '', ''
    exit_code = None if timed_out else proc.returncode
    return {
        'exit_code': exit_code,
        'stdout': out or '',
        'stderr': err or '',
        'timed_out': timed_out,
        'succeeded': (not timed_out) and exit_code in ok_codes,
    }


def invoke_process(file_path: str, argument_list: Sequence[str] = (), *,
                   working_directory: str | os.PathLike | None = None,
                   timeout_seconds: float = 300, retry_count: int = 0,
                   retry_delay_seconds: float = 2, success_exit_codes: Iterable[int] = (0,),
                   throw_on_failure: bool = False) -> ProcessResult:
    """Run an external CLI tool with capture, timeout, retry/backoff, and
    structured logging.

    TINA's single choke point for external processes. No shell is involved:
    arguments are passed as-is, never re-quoted. Fail-soft: returns a
    ProcessResult with succeeded=False rather than raising, unless
    throw_on_failure is set. Documented fail-fast exception: a missing
    executable raises TINAError immediately — nothing to retry.

    On timeout the whole process tree is killed (the child runs in its own
    process group) and exit_code is None.

    Args:
        file_path: Executable name (resolved on PATH) or path.
        argument_list: Arguments as a sequence.
        working_directory: Working directory. Defaults to the current one.
        timeout_seconds: Wall-clock limit per attempt, 1..86400. Default 300.
        retry_count: Extra attempts after a failure, 0..10. Default 0.
        retry_delay_seconds: Base backoff delay, doubling each retry,
            0.1..3600. Default 2.
        success_exit_codes: Exit codes treated as success. Default (0,).
        throw_on_failure: Raise TINAError after the final failed attempt
            instead of returning fail-soft.

    Returns:
        ProcessResult(file_path, argument_list, exit_code, stdout, stderr,
        timed_out, succeeded, attempts, duration_ms, started_at, finished_at).

    Examples:
        >>> r = tina.invoke_process('gh', ['pr', 'list', '--json', 'number'])
        >>> r.succeeded, r.stdout
        >>> tina.invoke_process('docker', ['pull', 'alpine'], retry_count=3, retry_delay_seconds=5)
    """
    if not 1 <= timeout_seconds <= 86400:
        raise ValueError('invoke_process: timeout_seconds must be within 1..86400')
    if not 0 <= retry_count <= 10:
        raise ValueError('invoke_process: retry_count must be within 0..10')
    if not 0.1 <= retry_delay_seconds <= 3600:
        raise ValueError('invoke_process: retry_delay_seconds must be within 0.1..3600')
    args = [str(a) for a in _as_list(argument_list)]
    ok_codes = tuple(int(c) for c in _as_list(success_exit_codes))
    cwd = str(working_directory) if working_directory is not None else os.getcwd()

    log_params = {
        'file_path': file_path,
        'argument_list': ' '.join(_redact_args(args)),
        'timeout_seconds': timeout_seconds,
        'retry_count': retry_count,
    }

    resolved = shutil.which(file_path)
    if not resolved:
        write_log('invoke_process', 'failed', parameters=log_params,
                  error_message=f'Executable not found: {file_path}')
        raise TINAError(f"invoke_process: executable '{file_path}' not found on PATH. "
                        '(Deliberate fail-fast — nothing to retry.)')
    # which() returns a relative path unchanged; Popen(cwd=...) would then
    # resolve it against working_directory instead of where it was found.
    resolved = os.path.abspath(resolved)

    write_log('invoke_process', 'started', parameters=log_params)
    started_at = _utcnow()
    t0 = time.perf_counter()

    attempts = 0
    try:
        while True:
            attempts += 1
            attempt = _run_once(resolved, args, cwd, timeout_seconds, ok_codes)
            if attempt['succeeded'] or attempts > retry_count:
                break
            reason = (f'timed out after {timeout_seconds}s' if attempt['timed_out']
                      else f"exit code {attempt['exit_code']}")
            write_log('invoke_process', 'retried', parameters=log_params,
                      error_message=reason, data={'attempt': attempts})
            time.sleep(retry_delay_seconds * 2 ** (attempts - 1))
    except BaseException as exc:
        # Interrupted, or the process could not start (e.g. a missing
        # working_directory): still leave a terminal event, then re-raise.
        write_log('invoke_process', 'failed', parameters=log_params,
                  duration_ms=(time.perf_counter() - t0) * 1000.0,
                  error_message=f'{type(exc).__name__}: {exc}' if str(exc) else type(exc).__name__,
                  data={'attempts': attempts})
        raise

    result = ProcessResult(
        file_path=file_path, argument_list=args, exit_code=attempt['exit_code'],
        stdout=attempt['stdout'], stderr=attempt['stderr'], timed_out=attempt['timed_out'],
        succeeded=attempt['succeeded'], attempts=attempts,
        duration_ms=(time.perf_counter() - t0) * 1000.0,
        started_at=started_at, finished_at=_utcnow())

    err = None
    if not result.succeeded:
        err = 'timed out' if result.timed_out else f'exit code {result.exit_code}'
    write_log('invoke_process', 'succeeded' if result.succeeded else 'failed',
              parameters=log_params, duration_ms=result.duration_ms, error_message=err,
              data={'exit_code': result.exit_code, 'attempts': attempts,
                    'timed_out': result.timed_out})

    if not result.succeeded and throw_on_failure:
        raise TINAError(f"invoke_process: '{file_path}' failed after {attempts} attempt(s): "
                        f'{result.stderr}')
    return result


# ============================================================================
# Pipeline
# ============================================================================

@dataclass
class StepResult:
    """One step's outcome inside a PipelineReport."""
    name: str
    status: str          # succeeded | failed | skipped | not_run
    attempts: int
    duration_ms: float
    error: str | None
    output: Any


@dataclass
class PipelineReport:
    """End-of-run report returned by invoke_pipeline."""
    pipeline_name: str
    succeeded: bool
    started_at: datetime
    finished_at: datetime
    duration_ms: float
    steps: list[StepResult]
    succeeded_count: int
    failed_count: int
    skipped_count: int
    not_run_count: int
    retried_count: int


def invoke_pipeline(steps: Sequence[dict], name: str = 'pipeline') -> PipelineReport:
    """Run a sequence of named steps fail-soft and return an end-of-run report.

    TINA's error philosophy made executable: steps retry with backoff,
    failures don't halt the run (unless a step is marked critical — the
    documented fail-fast exception: every later step is reported 'not_run'),
    skipped work is recorded, and the returned report states exactly what
    succeeded, failed, retried, and was skipped. The report's `succeeded` is
    True when no step failed (skipped/not_run steps don't count as failures
    on their own).

    Args:
        steps: Ordered list of step dicts. Each needs a unique `name`
            (case-insensitive) and exactly one of:
              run        - a callable taking no arguments; its return value
                           becomes the step output; raising = failure.
              file_path  - an external CLI, delegated to invoke_process.
            Optional per step: argument_list, timeout_seconds,
            success_exit_codes (process steps), retry_count,
            retry_delay_seconds (default 2.0), critical, skip.
            Retries are handled here, per step, not by invoke_process.
        name: Pipeline name used in logs and the report.

    Raises:
        ValueError: A malformed step list (empty, missing/duplicate name, not
            exactly one of run/file_path) — rejected before anything runs.

    Example:
        >>> report = tina.invoke_pipeline(name='release', steps=[
        ...     {'name': 'tests', 'file_path': 'python3', 'argument_list': ['-m', 'unittest'], 'critical': True},
        ...     {'name': 'build', 'file_path': 'make', 'retry_count': 1},
        ...     {'name': 'notify', 'run': lambda: 'done'},
        ... ])
        >>> print(tina.format_pipeline_report(report))
    """
    # --- Validation (fail-fast: malformed definitions are programming errors) ---
    if not steps:
        raise ValueError('invoke_pipeline: steps is empty; nothing to orchestrate.')
    seen: set[str] = set()
    for s in steps:
        sname = s.get('name')
        if not isinstance(sname, str) or not sname.strip():
            raise ValueError('invoke_pipeline: every step needs a non-empty name.')
        if sname.casefold() in seen:
            raise ValueError(f"invoke_pipeline: duplicate step name '{sname}'.")
        seen.add(sname.casefold())
        has_run = callable(s.get('run'))
        fp = s.get('file_path')
        has_file = isinstance(fp, str) and bool(fp.strip())
        if has_run == has_file:
            raise ValueError(f"invoke_pipeline: step '{sname}' must define exactly one of "
                             'run (callable) or file_path.')

    write_log('invoke_pipeline', 'started', parameters={'name': name, 'step_count': len(steps)})
    started_at = _utcnow()
    t0 = time.perf_counter()

    results: list[StepResult] = []
    total_retries = 0
    abort = False

    for s in steps:
        if abort:
            results.append(StepResult(s['name'], 'not_run', 0, 0.0, None, None))
            continue
        if s.get('skip'):
            write_log('invoke_pipeline', 'skipped', parameters={'name': name, 'step': s['name']})
            results.append(StepResult(s['name'], 'skipped', 0, 0.0, None, None))
            continue

        retry_count = int(s.get('retry_count', 0))
        retry_delay = float(s.get('retry_delay_seconds', 2.0))
        critical = bool(s.get('critical'))

        st0 = time.perf_counter()
        attempts = 0
        step_error: str | None = None
        output: Any = None
        succeeded = False

        while True:
            attempts += 1
            step_error = None
            try:
                if callable(s.get('run')):
                    output = s['run']()
                    succeeded = True
                else:
                    proc_kwargs: dict[str, Any] = {}
                    if 'timeout_seconds' in s:
                        proc_kwargs['timeout_seconds'] = s['timeout_seconds']
                    if 'success_exit_codes' in s:
                        proc_kwargs['success_exit_codes'] = s['success_exit_codes']
                    output = invoke_process(s['file_path'], s.get('argument_list', ()),
                                            **proc_kwargs)
                    succeeded = output.succeeded
                    if not succeeded:
                        step_error = ('timed out' if output.timed_out
                                      else f'exit code {output.exit_code}')
            except Exception as exc:
                succeeded = False
                step_error = str(exc) or type(exc).__name__

            if succeeded or attempts > retry_count:
                break

            total_retries += 1
            write_log('invoke_pipeline', 'retried', parameters={'name': name, 'step': s['name']},
                      error_message=step_error, data={'attempt': attempts})
            time.sleep(retry_delay * 2 ** (attempts - 1))

        results.append(StepResult(
            name=s['name'], status='succeeded' if succeeded else 'failed',
            attempts=attempts, duration_ms=(time.perf_counter() - st0) * 1000.0,
            error=None if succeeded else step_error, output=output))

        if not succeeded and critical:
            abort = True   # documented fail-fast exception: remaining steps are meaningless

    counts = {k: sum(1 for r in results if r.status == k)
              for k in ('succeeded', 'failed', 'skipped', 'not_run')}
    report = PipelineReport(
        pipeline_name=name, succeeded=counts['failed'] == 0, started_at=started_at,
        finished_at=_utcnow(), duration_ms=(time.perf_counter() - t0) * 1000.0,
        steps=results, succeeded_count=counts['succeeded'], failed_count=counts['failed'],
        skipped_count=counts['skipped'], not_run_count=counts['not_run'],
        retried_count=total_retries)

    write_log('invoke_pipeline', 'succeeded' if report.succeeded else 'failed',
              parameters={'name': name}, duration_ms=report.duration_ms,
              data={**counts, 'retried': total_retries})
    return report


def format_pipeline_report(report: PipelineReport) -> str:
    """Render an invoke_pipeline report as human-readable text.

    Presentation only — the report object stays the machine-facing truth.

    Args:
        report: The PipelineReport returned by invoke_pipeline.

    Example:
        >>> print(tina.format_pipeline_report(tina.invoke_pipeline(steps)))
    """
    icon = {'succeeded': '✔', 'failed': '✖', 'skipped': '⊘', 'not_run': '·'}
    overall = 'SUCCEEDED' if report.succeeded else 'FAILED'
    lines = [
        f"Pipeline '{report.pipeline_name}' {overall} in {round(report.duration_ms)}ms",
        f'  {report.succeeded_count} succeeded, {report.failed_count} failed, '
        f'{report.skipped_count} skipped, {report.not_run_count} not run, '
        f'{report.retried_count} retries',
    ]
    for s in report.steps:
        line = (f'  {icon.get(s.status, "?")} {s.name} [{s.status}] '
                f'{round(s.duration_ms)}ms, {s.attempts} attempt(s)')
        if s.error:
            line += f' — {s.error}'
        lines.append(line)
    return os.linesep.join(lines)


# ============================================================================
# Jobs
# ============================================================================

@dataclass(eq=False)
class Job:
    """Handle for a background job started by start_job."""
    name: str
    process: Any                      # multiprocessing.Process
    conn: Any                         # parent end of the result pipe
    started_at: float                 # time.monotonic()
    finished_at: float | None = None
    outcome: tuple | None = None      # ('ok', value) | ('err', message) once received
    elapsed_ms: float | None = None   # measured inside the job, start to return
    stopped: bool = False

    @property
    def pid(self) -> int | None:
        return self.process.pid

    @property
    def is_running(self) -> bool:
        """True while the job holds its name (any non-terminal state)."""
        return self.process.exitcode is None


@dataclass
class JobResult:
    """One job's outcome inside a JobsReport."""
    name: str
    status: str          # succeeded | failed | timeout
    output: Any
    error: str | None
    duration_ms: float


@dataclass
class JobsReport:
    """Report returned by wait_jobs."""
    succeeded: bool
    duration_ms: float
    jobs: list[JobResult]
    succeeded_count: int
    failed_count: int
    timeout_count: int


_jobs: list[Job] = []
_jobs_lock = threading.Lock()


def _reinit_locks_in_child() -> None:
    # A forked child must not inherit a lock some other parent thread held.
    global _log_thread_lock, _jobs_lock, _jobs
    _log_thread_lock = threading.Lock()
    _jobs_lock = threading.Lock()
    _jobs = []


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reinit_locks_in_child)


def _mp_context():
    # 'fork' lets lambdas/closures run as jobs. It is the platform default on
    # Linux; macOS defaults to 'spawn' because fork is unsafe alongside some
    # system frameworks, so TINA follows the platform there (and on Windows).
    methods = multiprocessing.get_all_start_methods()
    if 'fork' in methods and sys.platform != 'darwin':
        return multiprocessing.get_context('fork')
    return multiprocessing.get_context('spawn')


def _raise_exit(signum, _frame):
    raise SystemExit(128 + signum)


def _job_entry(conn, fn, args, kwargs) -> None:
    """Private. Runs inside the job's process."""
    if os.name == 'posix':
        with contextlib.suppress(OSError):
            os.setsid()   # own process group, so a stop reaches the job's tree
        # A stop starts with SIGTERM. Turning it into SystemExit lets cleanup
        # run first — notably invoke_process killing its own child tree,
        # which lives in a separate group the job-group kill cannot reach.
        signal.signal(signal.SIGTERM, _raise_exit)
    t0 = time.perf_counter()
    try:
        try:
            value = fn(*args, **kwargs)
            kind, payload = 'ok', value
        except BaseException as exc:  # report, never crash silently
            kind, payload = 'err', str(exc) or type(exc).__name__
        elapsed = (time.perf_counter() - t0) * 1000.0
        try:
            conn.send((kind, payload, elapsed))
        except Exception as exc:
            conn.send(('err', f'job result could not be sent back (not picklable?): {exc}',
                       elapsed))
    finally:
        conn.close()


def start_job(name: str, fn: Callable, args: Sequence = (), kwargs: dict | None = None) -> Job:
    """Start a named TINA background job in its own process.

    Runs `fn(*args, **kwargs)` in a separate process, so a job that
    outlives wait_jobs' timeout can genuinely be stopped (Python threads
    cannot be). The job's return value becomes its output; raising makes it
    'failed'. The name is held while the job is in any non-terminal state;
    the check-and-start is atomic, so a duplicate submitted while the first
    is still starting is refused too.

    Callable constraint: on Linux and other non-macOS POSIX systems jobs
    start with 'fork', so lambdas and closures work and the job sees a copy
    of the parent's state (including TINA's log root). On macOS and Windows
    'spawn' is used and `fn`, its arguments and its return value must be
    picklable (module-level functions). The return value must always be
    picklable (it crosses a pipe).

    Stopping (see wait_jobs) sends SIGTERM to the job's process group,
    which the job turns into SystemExit — so an invoke_process call inside
    the job kills its own child tree on the way out — then SIGKILLs what is
    left after 1 s. A job that blocks or ignores SystemExit can still leave
    invoke_process children behind; jobs cannot start jobs (they are
    daemonic processes).

    Args:
        name: Short job name, unique among currently running TINA jobs.
        fn: Work to run in the background.
        args: Positional arguments for fn.
        kwargs: Keyword arguments for fn.

    Raises:
        TINAError: A job with this name is still running.

    Example:
        >>> j = tina.start_job('pull-web', tina.invoke_process, args=('git', ['-C', '/src/web', 'pull']))
    """
    ctx = _mp_context()
    with _jobs_lock:
        existing = next((j for j in _jobs if j.name == name and j.is_running), None)
        if existing:
            raise TINAError(f"start_job: a job named '{name}' is already running "
                            f'(pid {existing.pid}).')
        parent_conn, child_conn = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_job_entry, args=(child_conn, fn, tuple(args), kwargs or {}),
                           name=f'TINA:{name}', daemon=True)
        with warnings.catch_warnings():
            # 3.12+ warns about fork() with threads alive; TINA re-inits its
            # own locks in the child (os.register_at_fork) to stay safe.
            warnings.simplefilter('ignore', DeprecationWarning)
            proc.start()
        child_conn.close()
        job = Job(name=name, process=proc, conn=parent_conn, started_at=time.monotonic())
        _jobs.append(job)

    write_log('start_job', 'started', parameters={'name': name},
              data={'job_id': proc.pid, 'kind': 'process'})
    return job


def _stop_jobs(jobs: Sequence[Job], grace: float = 1.0) -> None:
    """Private. SIGTERM each job's process group, allow `grace` seconds for
    cleanup, then SIGKILL whatever is left of the group."""
    live = [j for j in jobs if j.process.exitcode is None]
    if os.name == 'posix':
        for j in live:
            with contextlib.suppress(OSError):
                os.killpg(j.process.pid, signal.SIGTERM)
        end = time.monotonic() + grace
        for j in live:
            j.process.join(max(0.0, end - time.monotonic()))
        for j in live:
            with contextlib.suppress(OSError):
                os.killpg(j.process.pid, signal.SIGKILL)   # stragglers in the group
    for j in live:
        with contextlib.suppress(Exception):
            j.process.kill()
        j.process.join(5)


def _collect_outcome(job: Job, deadline: float) -> None:
    """Private. The job's pipe or process sentinel is ready: record its outcome."""
    try:
        if job.conn.poll(0):
            kind, payload, elapsed = job.conn.recv()
            job.outcome, job.elapsed_ms = (kind, payload), elapsed
        else:
            raise EOFError
    except (EOFError, OSError):
        job.process.join(1)
        job.outcome = ('err', 'job process exited without a result '
                              f'(exit code {job.process.exitcode})')
    except Exception as exc:   # e.g. a result that pickles but will not unpickle
        job.outcome = ('err', f'job result could not be received: {exc}')
    job.finished_at = time.monotonic()
    job.process.join(max(0.1, min(5.0, deadline - time.monotonic())))


def wait_jobs(jobs: Job | Sequence[Job] | None = None, *, all_jobs: bool = False,
              timeout_seconds: float = 600, keep: bool = False) -> JobsReport:
    """Wait on TINA jobs, collect results fail-soft, and report.

    Bounded wait — `timeout_seconds` is ONE total deadline across all the
    jobs, not per job. Jobs still running at the deadline are stopped
    (SIGTERM to their process group, SIGKILL 1 s later) and reported as
    'timeout'. A job's duration_ms is measured inside the job. One job's
    failure never blocks collection of the rest. Collected jobs are removed
    from TINA's job table unless keep=True.

    Args:
        jobs: Job handle(s) returned by start_job.
        all_jobs: Collect every job in TINA's job table instead.
        timeout_seconds: Maximum total wait, 1..86400. Default 600.
        keep: Leave collected jobs in the job table (for re-inspection). A
            finished job never blocks reuse of its name.

    Returns:
        JobsReport(succeeded, duration_ms, jobs=[JobResult(name, status,
        output, error, duration_ms)], succeeded_count, failed_count,
        timeout_count). An empty selection is an empty, successful report.

    Example:
        >>> report = tina.wait_jobs(all_jobs=True, timeout_seconds=120)
        >>> [(j.name, j.status) for j in report.jobs]
    """
    if not 1 <= timeout_seconds <= 86400:
        raise ValueError('wait_jobs: timeout_seconds must be within 1..86400')
    if all_jobs:
        with _jobs_lock:
            collected = list(_jobs)
    elif jobs is None:
        raise ValueError('wait_jobs: pass jobs, or all_jobs=True.')
    else:
        collected = [jobs] if isinstance(jobs, Job) else list(jobs)

    t0 = time.perf_counter()
    deadline = time.monotonic() + timeout_seconds

    # Drain results as they arrive (before join: a large result would
    # otherwise block the child on a full pipe forever). Watch each job's
    # process sentinel too, so a job that died without writing is noticed
    # even if a stray copy of its pipe's write end is still open somewhere.
    pending = [j for j in collected if j.outcome is None]
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        waitables: dict[Any, Job] = {}
        for j in pending:
            waitables[j.conn] = j
            waitables[j.process.sentinel] = j
        ready = multiprocessing.connection.wait(list(waitables), timeout=remaining)
        for obj in ready:
            job = waitables[obj]
            if job in pending:
                pending.remove(job)
                _collect_outcome(job, deadline)

    if pending:   # past the deadline
        _stop_jobs(pending)
        for job in pending:
            job.stopped = True
            job.finished_at = time.monotonic()

    results: list[JobResult] = []
    for job in collected:
        if job.stopped:
            status, output = 'timeout', None
            error = f'still running after {timeout_seconds}s; stopped'
        elif job.outcome and job.outcome[0] == 'ok':
            status, output, error = 'succeeded', job.outcome[1], None
        else:
            status, output = 'failed', None
            error = job.outcome[1] if job.outcome else 'no result'
        if job.elapsed_ms is not None:
            dur = job.elapsed_ms
        else:
            dur = ((job.finished_at - job.started_at) * 1000.0) if job.finished_at else 0.0
        if status != 'succeeded':
            write_log('wait_jobs', 'failed', parameters={'name': job.name}, error_message=error)
        results.append(JobResult(job.name, status, output, error, dur))

        if not keep:
            with contextlib.suppress(Exception):
                job.conn.close()
            with _jobs_lock:
                if job in _jobs:
                    _jobs.remove(job)

    counts = {k: sum(1 for r in results if r.status == k)
              for k in ('succeeded', 'failed', 'timeout')}
    report = JobsReport(
        succeeded=counts['failed'] == 0 and counts['timeout'] == 0,
        duration_ms=(time.perf_counter() - t0) * 1000.0, jobs=results,
        succeeded_count=counts['succeeded'], failed_count=counts['failed'],
        timeout_count=counts['timeout'])

    write_log('wait_jobs', 'succeeded' if report.succeeded else 'failed',
              duration_ms=report.duration_ms, data=counts)
    return report


# ============================================================================
# Relay
# ============================================================================

_REPO_ROOT = MODULE_ROOT.parent
_SKILL_NAME = re.compile(r'[a-z0-9][a-z0-9-]*')


def new_skill_scaffold(skill_name: str, script_path: str | os.PathLike, description: str,
                       relay_root: str | os.PathLike | None = None) -> dict:
    """Scaffold a lifecycle Stage 1 script into a Stage 2 skill folder.

    Creates relay/staging/<skill_name>/ containing a SKILL.md generated from
    relay/templates/SKILL-template.md and a scripts/ copy of the source
    script — ready for skill-creator to formalize and eval. Refuses to
    overwrite an existing staging folder (deliberate fail-fast: an
    in-progress draft must be deleted explicitly).

    Args:
        skill_name: Kebab-case skill name; becomes the staging folder name.
        script_path: Path to the proven ad hoc script to graduate.
        description: One-line description for the SKILL.md frontmatter.
        relay_root: The relay/ directory. Defaults to <repo>/relay. Override
            in tests.

    Returns:
        {'skill_name', 'path', 'skill_md', 'script'}.

    Raises:
        ValueError: skill_name is not kebab-case.
        TINAError: missing script, existing staging folder, missing template.

    Example:
        >>> tina.new_skill_scaffold('gh-pr-sweep', './sweep.py', 'Sweeps stale PRs via gh.')
    """
    if not _SKILL_NAME.fullmatch(skill_name or ''):
        raise ValueError(f"new_skill_scaffold: '{skill_name}' is not a kebab-case name "
                         '(^[a-z0-9][a-z0-9-]*$).')
    script = Path(script_path)
    root = Path(relay_root) if relay_root else _REPO_ROOT / 'relay'
    if not script.is_file():
        raise TINAError(f'new_skill_scaffold: script not found: {script}')
    target = root / 'staging' / skill_name
    if target.exists():
        raise TINAError(f"new_skill_scaffold: '{target}' already exists. "
                        'Delete it deliberately or choose another name.')
    template = root / 'templates' / 'SKILL-template.md'
    if not template.exists():
        raise TINAError(f'new_skill_scaffold: template missing: {template} '
                        '(expected at relay/templates/SKILL-template.md).')

    write_log('new_skill_scaffold', 'started',
              parameters={'skill_name': skill_name, 'script_path': str(script)})
    t0 = time.perf_counter()

    (target / 'scripts').mkdir(parents=True)
    dest_script = target / 'scripts' / script.name
    shutil.copy2(script, dest_script)

    skill_md = (template.read_text(encoding='utf-8-sig')
                .replace('{{SKILL_NAME}}', skill_name)
                .replace('{{DESCRIPTION}}', description)
                .replace('{{SCRIPT_FILE}}', script.name)
                .replace('{{DATE}}', _utcnow().strftime('%Y-%m-%d')))
    (target / 'SKILL.md').write_text(skill_md, encoding='utf-8')

    write_log('new_skill_scaffold', 'succeeded', parameters={'skill_name': skill_name},
              duration_ms=(time.perf_counter() - t0) * 1000.0)
    return {
        'skill_name': skill_name,
        'path': str(target),
        'skill_md': str(target / 'SKILL.md'),
        'script': str(dest_script),
    }


def register_baked_function(function_name: str, skill_path: str | os.PathLike,
                            eval_evidence_path: str | os.PathLike, notes: str = '',
                            destination_root: str | os.PathLike | None = None) -> dict:
    """Record provenance for a skill baked into tina.py (lifecycle 2 -> 3).

    The mechanical half of the relay's proof bar. Verifies the baked function
    is exported (listed in tina.__all__) and that eval evidence exists on
    disk, then copies the skill into TINA/skills-source/<function_name>/ and
    writes provenance.json. Raises on any missing precondition — deliberate
    fail-fast: no evidence, no bake. Re-registering overwrites the copy but
    preserves first_baked_at.

    Args:
        function_name: The exported TINA function the skill's logic became.
        skill_path: The skill folder (must contain SKILL.md) it was baked from.
        eval_evidence_path: skill-creator's eval loop output that cleared the gate.
        notes: Why this function exists; quirks; scope. Free text.
        destination_root: skills-source directory. Defaults to
            <module>/skills-source. Override in tests.

    Returns:
        The provenance record (dict).

    Example:
        >>> tina.register_baked_function('sweep_prs', './relay/staging/gh-pr-sweep',
        ...     './evals/gh-pr-sweep-run3.json', notes='Sweeps stale PRs.')
    """
    if function_name not in __all__ or not callable(globals().get(function_name)):
        raise TINAError(f"register_baked_function: '{function_name}' is not an exported TINA "
                        'function. Bake first, register second.')
    skill = Path(skill_path)
    evidence = Path(eval_evidence_path)
    if not (skill / 'SKILL.md').exists():
        raise TINAError(f"register_baked_function: '{skill}' has no SKILL.md — not a skill folder.")
    if not evidence.exists():
        raise TINAError(f"register_baked_function: eval evidence not found at '{evidence}'. "
                        'The formal eval loop is mandatory — no evidence, no bake.')

    write_log('register_baked_function', 'started',
              parameters={'function_name': function_name, 'skill_path': str(skill)})
    t0 = time.perf_counter()

    # Best-effort commit capture — dogfoods invoke_process.
    git_commit = 'unknown'
    try:
        g = invoke_process('git', ['rev-parse', 'HEAD'], working_directory=_REPO_ROOT,
                           timeout_seconds=30)
        if g.succeeded:
            git_commit = g.stdout.strip()
    except Exception:
        pass   # git absent: provenance must not block on VCS state

    dest = Path(destination_root) if destination_root else MODULE_ROOT / 'skills-source'
    dest = dest / function_name
    now = _iso(_utcnow())
    first_baked_at = now
    prov_path = dest / 'provenance.json'
    if prov_path.exists():
        with contextlib.suppress(Exception):
            first_baked_at = json.loads(prov_path.read_text(encoding='utf-8-sig'))['first_baked_at']

    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(skill, dest)

    provenance = {
        'function': function_name,
        'skill': skill.resolve().name,
        'skill_path_at_bake': str(skill.resolve()),
        'eval_evidence': str(evidence.resolve()),
        'first_baked_at': first_baked_at,
        'baked_at': now,
        'git_commit': git_commit,
        'notes': notes,
        'grounding_ref': 'relay/RELAY.md — Lifecycle Stage 2 -> 3',
    }
    prov_path.write_text(json.dumps(provenance, indent=2, ensure_ascii=False) + '\n',
                         encoding='utf-8')

    write_log('register_baked_function', 'succeeded', parameters={'function_name': function_name},
              duration_ms=(time.perf_counter() - t0) * 1000.0, data={'git_commit': git_commit})
    return provenance


def get_provenance(destination_root: str | os.PathLike | None = None) -> list[dict]:
    """List provenance records for every baked TINA function.

    Reads skills-source/*/provenance.json. Corrupt records are skipped with a
    warning. Functions without a record are bootstrap infrastructure (the
    scaffold itself); anything else missing a record is a lifecycle
    violation. Pure getter — does not log.

    Args:
        destination_root: skills-source directory. Defaults to
            <module>/skills-source.

    Example:
        >>> [(p['function'], p['skill'], p['baked_at']) for p in tina.get_provenance()]
    """
    root = Path(destination_root) if destination_root else MODULE_ROOT / 'skills-source'
    if not root.exists():
        return []
    records = []
    for file in sorted(root.rglob('provenance.json')):
        try:
            records.append(json.loads(file.read_text(encoding='utf-8-sig')))
        except (OSError, ValueError):
            warnings.warn(f'get_provenance: skipping corrupt record: {file}')
    return records


# ============================================================================
# Discovery
# ============================================================================

GUIDANCE_BEGIN = '<!-- TINA:BEGIN — managed by Update-TINAUserGuidance; edits inside are overwritten -->'
GUIDANCE_END = '<!-- TINA:END -->'


@dataclass
class GuidanceResult:
    """Result object of update_user_guidance."""
    path: str
    block: str
    graduated_count: int
    created: bool
    updated: bool
    preview: bool


def update_user_guidance(path: str | os.PathLike | None = None,
                         preview: bool = False) -> GuidanceResult:
    """Create or refresh TINA's managed block in the user-level CLAUDE.md.

    Makes TINA discoverable to Claude Code sessions in ANY project, not just
    this repo — a project CLAUDE.md only reaches sessions whose working
    directory is inside it.

    Ownership is limited to a delimited block:

        <!-- TINA:BEGIN ... -->  ...managed...  <!-- TINA:END -->

    Everything outside those markers is preserved byte-for-byte. If the file
    does not exist it is created containing only the block. Running this
    repeatedly is idempotent — the block is replaced in place, never
    appended. (The markers are the same ones the PowerShell module writes,
    so the two ports manage one block, not two.)

    The block is REGENERATED from current module state (module path plus the
    graduated functions in skills-source/), so it accumulates exactly as
    TINA accumulates. It is deliberately terse: this file loads into every
    session on the machine, so every line is a standing context cost.

    Args:
        path: Target CLAUDE.md. Defaults to ~/.claude/CLAUDE.md. Override in
            tests — never point tests at the real file.
        preview: Return the block that WOULD be written, touching nothing.

    Example:
        >>> print(tina.update_user_guidance(preview=True).block)
        >>> tina.update_user_guidance()   # writes ~/.claude/CLAUDE.md
    """
    target = Path(path) if path else Path.home() / '.claude' / 'CLAUDE.md'
    module_path = MODULE_ROOT / 'tina.py'
    cli_path = _REPO_ROOT / 'bin' / 'tina'
    guide = _REPO_ROOT / 'USER-GUIDE.md'

    graduated = sorted(get_provenance(), key=lambda p: str(p.get('function', '')))
    if graduated:
        grad_lines = '\n'.join(f"  - `{p.get('function')}` — from the `{p.get('skill')}` skill."
                               for p in graduated)
    else:
        grad_lines = '  - (none yet — bake one via the relay: see RELAY.md)'

    block = f"""{GUIDANCE_BEGIN}
## TINA — orchestration toolbox (v{VERSION})

TINA wraps external CLI tools with capture, timeout, retry, and structured
logging. Prefer it over hand-rolling process handling, timing, or exit-code
capture.

- **Python (3.10+, stdlib only):** `{module_path}` —
  `sys.path.insert(0, '{MODULE_ROOT}'); import tina`
- **Bash:** `{cli_path} run -- git status` (passes output and exit code
  through, logs the call); `tina --help` lists the pipeline/parallel/log commands.
- **Core functions:** `invoke_process` (one CLI call, retry/timeout),
  `invoke_pipeline` (ordered steps, fail-soft, end-of-run report),
  `start_job`/`wait_jobs` (parallel), `get_log` (what happened).
- **Graduated capabilities:**
{grad_lines}
- **Before writing a throwaway script, in this order:** (1) a graduated
  capability above or an installed skill; (2) `tina adhoc find "<what it
  must do>"`, which lists matching TINA functions and skills first, then
  kept scripts; read a script hit with `tina adhoc show <hash>` before
  reusing it via `tina adhoc run <hash> -- ARGS`; (3) only then write a new
  one, and run it as `tina adhoc run script.py --intent "<one line>"
  --keywords k1,k2,k3 -- ARGS` (reuse keywords `find` showed) so it is kept
  and its reuse counted. `tina adhoc candidates` lists scripts reused across
  sessions: offer the relay (`tina scaffold`) for those.
- **Full guide:** `{guide}`
{GUIDANCE_END}"""

    if preview:
        return GuidanceResult(str(target), block, len(graduated), False, False, True)

    write_log('update_user_guidance', 'started',
              parameters={'path': str(target), 'graduated': len(graduated)})
    t0 = time.perf_counter()

    created = False
    existing = ''
    if target.exists():
        # newline='': keep CRLF/CR exactly as the user wrote them.
        with open(target, encoding='utf-8-sig', newline='') as fh:
            existing = fh.read()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        created = True

    pattern = re.compile(re.escape(GUIDANCE_BEGIN) + '.*?' + re.escape(GUIDANCE_END), re.DOTALL)
    had_block = bool(pattern.search(existing))
    if had_block:
        content = pattern.sub(lambda _m: block, existing)   # callable: no escape processing
    elif not existing.strip():
        content = block
    else:
        content = existing.rstrip() + '\n\n' + block
    if not content.endswith('\n'):
        content += '\n'
    tmp = target.with_name(target.name + '.tina-tmp')
    with open(tmp, 'w', encoding='utf-8', newline='') as fh:
        fh.write(content)
    os.replace(tmp, target)   # atomic: a crash never leaves a half-written CLAUDE.md

    write_log('update_user_guidance', 'succeeded', parameters={'path': str(target)},
              duration_ms=(time.perf_counter() - t0) * 1000.0,
              data={'created': created, 'replaced_block': had_block,
                    'graduated': len(graduated)})
    return GuidanceResult(str(target), block, len(graduated), created, had_block, False)


# ============================================================================
# Ad hoc script store — lifecycle Stage 0 (Python port only)
# ============================================================================
#
# Stage 1 scripts used to vanish with the session scratchpad, so "this was
# useful twice" rested on an agent's memory. The store keeps every ad hoc
# script an agent runs or saves, with the intent behind it, so reuse is
# recorded rather than remembered:
#
#   ~/.tina/scripts/adhoc/<sha256>.<ext>   the code (secrets masked), 0600
#   ~/.tina/tina.db                        SQLite index, 0600:
#       scripts   one row per distinct script (content-addressed)
#       keywords  up to 6 keywords per script: the cheap stand-in for embeddings
#       runs      one row per save/run: intent, project, session, outcome
#       search    FTS5 index over intents + keywords (optional; the keyword
#                 tier works without it)
#
# Search is keyword-first: query terms are matched against each script's
# keywords (light stemming, prefix match), then FTS5/bm25 over every intent
# ever recorded for the script fills in the rest. TINA's own functions and
# installed skills are searched too and ranked above scripts, so the store
# never out-competes what a script graduated into. A vector tier can be added
# later as one more table keyed by hash; nothing here would need migrating.
#
# Capture never delays or breaks the work: the script runs first, and the
# store is written afterwards in one transaction. A store failure comes back
# as `capture_error` next to the real result. Running a stored script by hash
# needs only the file on disk, not the database.

_ADHOC_SCHEMA_VERSION = 1
_ADHOC_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS scripts (
        hash TEXT PRIMARY KEY,
        filename TEXT NOT NULL,
        language TEXT NOT NULL,
        intent TEXT NOT NULL,
        source_path TEXT,
        masked INTEGER NOT NULL DEFAULT 0,
        superseded_by TEXT,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS keywords (
        hash TEXT NOT NULL REFERENCES scripts(hash),
        keyword TEXT NOT NULL,
        source TEXT NOT NULL,
        PRIMARY KEY (hash, keyword))""",
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        hash TEXT NOT NULL REFERENCES scripts(hash),
        kind TEXT NOT NULL,
        at TEXT NOT NULL,
        intent TEXT,
        project TEXT,
        session TEXT,
        arguments TEXT,
        exit_code INTEGER,
        succeeded INTEGER,
        timed_out INTEGER,
        duration_ms REAL)""",
    'CREATE INDEX IF NOT EXISTS runs_by_hash ON runs(hash)',
)
_ADHOC_FTS = ("CREATE VIRTUAL TABLE IF NOT EXISTS search USING "
              "fts5(hash UNINDEXED, intents, keywords, tokenize='porter unicode61')")

_MAX_KEYWORDS = 6     # most a script carries; agent keywords displace derived ones
_AUTO_KEYWORDS = 4    # how many are derived from the intent when none are given
_HASH_REF = re.compile(r'[0-9a-f]{6,64}')
_MAX_TOOL_HITS = 3    # TINA functions / skills shown above scripts in find

# A name is secret-shaped when its LAST component is a secret word:
# GITHUB_TOKEN, db_pass, x-api-key, client_secret — not TOKEN_URL,
# MAX_TOKENS, tokenizer_name or CREDENTIALS_FILE.
_SECRET_NAME = (r'(?<![A-Za-z0-9_-])(?:[A-Za-z0-9]+[_-]){0,12}(?:token|secret|password|passwd|passphrase|pwd|pass'
                r'|api[_-]?key|credentials?|auth|authorization|(?:secret|private|access)[_-]?key)'
                r'(?![A-Za-z0-9_])')
_PLAIN_SUFFIXES = frozenset({'.env', '.yaml', '.yml', '.ini', '.conf', '.cfg', '.properties',
                             '.toml', '.txt', '.md', '.json', '.sql', '.netrc', '.npmrc'})
# Interpreters and extensions of programming languages, where `token=token,`
# is code. Deny-by-default: anything NOT recognised here is treated as plain
# (more masking), so an unknown shell or data format can never leak.
_CODE_INTERPRETERS = frozenset({'python', 'pypy', 'node', 'deno', 'bun', 'ts-node',
                                'tsx', 'ruby', 'perl', 'php', 'lua', 'luajit', 'pwsh',
                                'powershell', 'rscript', 'julia', 'java', 'kotlin', 'swift', 'go',
                                'groovy', 'scala', 'elixir', 'erl', 'escript', 'tclsh', 'awk',
                                'gawk'})
_CODE_SUFFIXES = frozenset({'.py', '.pyw', '.js', '.mjs', '.cjs', '.ts', '.mts', '.cts', '.rb',
                            '.pl', '.pm', '.php', '.lua', '.ps1', '.psm1', '.r', '.jl', '.go',
                            '.rs', '.java', '.kt', '.kts', '.swift', '.groovy', '.scala', '.exs',
                            '.tcl', '.awk'})


_SHELL_NAMES = frozenset({'bash', 'sh', 'zsh', 'dash', 'ksh', 'mksh', 'ash', 'yash', 'fish',
                          'busybox', 'csh', 'tcsh'})
_SHELL_SUFFIXES = frozenset({'.sh', '.bash', '.zsh', '.ksh', '.fish', '.csh'})


# Launchers run something else; _resolve_program looks past them.
_LAUNCHERS = frozenset({'uv', 'uvx', 'env', 'sudo', 'doas', 'nice', 'nohup', 'time', 'timeout',
                        'exec', 'command', 'xargs', 'npx', 'pipx', 'poetry', 'pipenv'})
_STRICTNESS = {'code': 0, 'shell': 1, 'data': 2}


_LAUNCHER_ARG_OPTS = frozenset({'-u', '--user', '-g', '--group', '-C', '--chdir', '-n',
                                '--adjustment', '-s', '--signal', '-k', '--kill-after',
                                '--with', '--python', '-p', '--package'})


def _resolve_program(argv: Sequence[str]) -> str | None:
    """Private. The program that really runs a file, looking past launchers:
    ['sudo', '-u', 'x', 'bash'] -> 'bash'; ['timeout', '10', 'python3'] ->
    'python'; ['uv', 'run', '--script'] -> 'python'. None when nothing is
    left to name it (the caller then treats the file as data)."""
    i, argv = 0, list(argv)
    while i < len(argv):
        name = re.sub(r'[\d.]+$', '', os.path.basename(argv[i])).lower()
        if name not in _LAUNCHERS:
            return name or None
        launcher, i = name, i + 1
        while i < len(argv):   # skip the launcher's own options and arguments
            tok = argv[i]
            if tok in _LAUNCHER_ARG_OPTS:
                i += 2
            elif (tok.startswith('-') or tok in ('run', 'exec', 'x', 'tool')
                  or re.fullmatch(r'[\d.]+[smhd]?', tok) or ('=' in tok and not tok.startswith('/'))):
                i += 1
            else:
                break
        if i >= len(argv):
            # `uv run --script` / `uv run` / `uvx` with no program: Python runs the file.
            return 'python' if launcher in ('uv', 'uvx') else None
    return None


def _program_mode(program: str, suffix: str) -> str:
    """Private. Masking mode implied by the (already resolved) program."""
    name = (program or '').lower()
    if name in _SHELL_NAMES:
        return 'shell'
    return 'code' if name in _CODE_INTERPRETERS else 'data'


def _text_mode(path: Path, text: str, language: str, interpreter: str | None = None) -> str:
    """Private. How bare `NAME=value` / `name: value` lines are read, for masking:

    - 'data'  (.env, YAML, config, .txt, .netrc, and anything unrecognised):
      every such value is a value; mask the whole non-blank run.
    - 'shell' (a shell runs it): `NAME=` values up to a command separator,
      plus `name: value` lines (heredocs).
    - 'code'  (a programming language runs it): `token=token,` is a keyword
      argument; bare values are left alone.

    The file decides first: its shebang (the program that runs it), else its
    extension. An explicit `interpreter` can only make masking STRICTER,
    never weaker. Deny-by-default: unknown means 'data'.
    """
    suffix = path.suffix.lower()
    if path.name.startswith('.env') or suffix in _PLAIN_SUFFIXES:
        mode = 'data'
    elif _shebang_cmd(text):
        mode = _program_mode(language, suffix)
    elif suffix in _SHELL_SUFFIXES:
        mode = 'shell'
    else:
        mode = 'code' if suffix in _CODE_SUFFIXES else 'data'
    if interpreter:
        other = _program_mode(interpreter, suffix)
        if _STRICTNESS[other] > _STRICTNESS[mode]:
            mode = other
    return mode


_NOT_SECRETS = frozenset({'true', 'false', 'null', 'none', 'nil', 'yes', 'no', 'on', 'off',
                          'required', 'optional', 'changeme', '~'})


def _is_reference(value: str) -> bool:
    """Private. A value that names a secret rather than holding one: $VAR,
    ${VAR}, a {template}, a URL, or a YAML/config literal (true, null, …).
    (A literal secret that starts with '$' is therefore kept: accepted cost.)"""
    return (value.startswith('$') or '${' in value or '://' in value
            or value.strip().lower() in _NOT_SECRETS
            or re.search(r'\{[^{}]*\}', value) is not None)


def _keep_or_mask(m, value_group: int, build):
    return m.group(0) if _is_reference(m.group(value_group)) else build(m)


# (pattern, replacement, scope). scope 'all' always applies; 'shell' and
# 'data' only in that _text_mode, never in code, where `token=token,` is a
# keyword argument, not an assignment.
_CONTENT_SECRET_PATTERNS = (
    # PEM / PGP private keys: keep the armour lines, drop the body.
    (re.compile(r'(-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?)-----)(.*?)(-----END \2-----)',
                re.DOTALL),
     lambda m: f'{m.group(1)}\n{_REDACTED}\n{m.group(4)}', 'all'),
    # Well-known token formats, wherever they appear.
    (_TOKEN_FORMATS, lambda m: _REDACTED, 'all'),
    # A secret-named name given a quoted literal: API_KEY = "x", "token": 'x',
    # os.environ['GITHUB_TOKEN'] = 'x'.
    (re.compile(r'(?i)(' + _SECRET_NAME + r'["\']?\]?\s*[:=]\s*)(["\'])([^"\'\n]{4,})\2'),
     lambda m: _keep_or_mask(m, 3, lambda m: f'{m.group(1)}{m.group(2)}{_REDACTED}{m.group(2)}'),
     'all'),
    # Data (.env, YAML, config): the whole non-blank value. token: abc, X_KEY=a;b
    (re.compile(r'(?im)^(\s*(?:export\s+)?' + _SECRET_NAME + r'\s*[=:][ \t]*)'
                r'([^\s"\']{4,})(?=\s|$)'),
     lambda m: _keep_or_mask(m, 2, lambda m: f'{m.group(1)}{_REDACTED}'), 'data'),
    # Shell: up to a real command separator (whitespace, `; `, &&, ||, `| `),
    # so `PASSWORD=x; ./run.sh` keeps its second command, while `X=a;b` (no
    # space) is masked whole. Calls like $(…) or get_token() are not values.
    (re.compile(r'(?im)^(\s*(?:export\s+)?' + _SECRET_NAME + r'\s*=[ \t]*)'
                r'([^\s"\'#()\[\]{}`]{4,}?)(?=\s|#|$|;\s|;$|&&|\|\||\|\s)'),
     lambda m: _keep_or_mask(m, 2, lambda m: f'{m.group(1)}{_REDACTED}'), 'shell'),
    # Shell: `name: value` lines too (a YAML or .env heredoc inside a script).
    (re.compile(r'(?im)^(\s*' + _SECRET_NAME + r'\s*:[ \t]*)([^\s"\']{4,})(?=\s|$)'),
     lambda m: _keep_or_mask(m, 2, lambda m: f'{m.group(1)}{_REDACTED}'), 'shell'),
    # A literal credential after an auth scheme: "Authorization: Bearer abc…"
    (re.compile(r'(?i)\b((?:proxy-)?authorization\s*:\s*(?:bearer|basic|token)\s+)'
                r'([A-Za-z0-9._~+/-]{8,}=*)'),
     lambda m: f'{m.group(1)}{_REDACTED}', 'all'),
    (re.compile(r'(?i)\b(bearer\s+)([A-Za-z0-9._~+/-]{16,}=*)'),
     lambda m: f'{m.group(1)}{_REDACTED}', 'all'),
    # A password in URL userinfo: https://user:pass@host. The scheme is
    # bounded so long lines cannot backtrack quadratically.
    (_URL_PASSWORD,
     lambda m: m.group(0) if m.group(3).startswith('$') or '{' in m.group(3)
     else f'{m.group(1)}{m.group(2)}:{_REDACTED}@', 'all'),
)

_EXT_LANG = {'.py': 'python', '.sh': 'bash', '.bash': 'bash', '.zsh': 'zsh', '.js': 'node',
             '.mjs': 'node', '.cjs': 'node', '.rb': 'ruby', '.pl': 'perl', '.ps1': 'pwsh',
             '.php': 'php', '.lua': 'lua'}
_LANG_CMD = {'python': ['python3'], 'bash': ['bash'], 'sh': ['sh'], 'zsh': ['zsh'],
             'node': ['node'], 'ruby': ['ruby'], 'perl': ['perl'], 'pwsh': ['pwsh', '-File'],
             'php': ['php'], 'lua': ['lua']}
_LANG_EXT = {'python': '.py', 'bash': '.sh', 'sh': '.sh', 'zsh': '.zsh', 'node': '.js',
             'ruby': '.rb', 'perl': '.pl', 'pwsh': '.ps1', 'php': '.php', 'lua': '.lua'}

_STOPWORDS = frozenset("""
a an the and or of to for in on at by with from into via as is are be been this that these
those it its using use uses used run runs script scripts file files tool tools helper quick
simple small some all any each every my our your new get gets make makes do does then than
over per out up so not no can will just also which what when how one two few we us me if
""".split())
_TOKEN = re.compile(r'[a-z0-9][a-z0-9+#]*')


@dataclass
class AdhocScript:
    """Result object of save_adhoc_script: one stored, content-addressed script."""
    hash: str
    path: str
    language: str
    intent: str
    keywords: list[str]
    masked: int
    is_new: bool
    similar: list[dict] = field(default_factory=list)
    superseded_by: str | None = None


@dataclass
class AdhocRun:
    """Result object of invoke_adhoc_script (fail-soft: check `succeeded`).

    `process` is the ProcessResult of the run. `capture_error` is set when
    the store could not record the script or the run; the run itself still
    happened and `succeeded` reflects it.
    """
    hash: str | None
    script: AdhocScript | None
    process: ProcessResult
    succeeded: bool
    capture_error: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class AdhocMatch:
    """One hit from find_adhoc_scripts, best first.

    `kind` is 'function' (an exported TINA function: use it), 'skill' (an
    installed Claude skill: use it) or 'script' (a stored ad hoc script:
    read it with get_adhoc_script before reusing it). For a function or
    skill, `hash` is empty and `path` names it.
    """
    kind: str
    hash: str
    intent: str
    keywords: list[str]
    language: str
    path: str
    keyword_hits: int
    uses: int
    sessions: int
    last_used: str
    superseded_by: str | None = None


def _adhoc_root() -> Path:
    """Private. ~/.tina, or $TINA_HOME. Resolved per call so a test's temp
    HOME (or TINA_HOME) always applies."""
    env = os.environ.get('TINA_HOME')
    return Path(env) if env else Path.home() / '.tina'


def _private_dir(path: Path) -> Path:
    """Private. Create `path` (and parents) with the leaf at 0700."""
    if not path.is_dir():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    return path


def _scripts_dir(create: bool = False) -> Path:
    d = _adhoc_root() / 'scripts' / 'adhoc'
    if create:
        _private_dir(_private_dir(_private_dir(_adhoc_root()) / 'scripts') / 'adhoc')
    return d


def _db_timeout() -> float:
    try:
        return max(0.0, float(os.environ.get('TINA_DB_TIMEOUT', '10')))
    except ValueError:
        return 10.0


@contextlib.contextmanager
def _adhoc_db(write: bool = True, timeout: float | None = None):
    """Private. One short-lived connection per call; never held across a fork.

    Yields (conn, has_fts). A write connection creates the store if needed
    and holds one IMMEDIATE transaction (so concurrent writers serialize,
    and a read-then-insert cannot race), committed on success. A read
    connection opens the file read-only, writes nothing, and yields
    (None, False) when there is no store yet.
    """
    import sqlite3   # stdlib, but imported lazily: a build without it only loses the store
    db = _adhoc_root() / 'tina.db'
    timeout = _db_timeout() if timeout is None else timeout
    if not write:
        if not db.is_file():
            yield None, False
            return
        conn = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout,
                               isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f'PRAGMA busy_timeout = {int(timeout * 1000)}')
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            if 'scripts' in names and 'filename' not in {
                    r[1] for r in conn.execute('PRAGMA table_info(scripts)')}:
                raise TINAError(f'{db} has a pre-release layout; move it aside and retry')
            if 'scripts' not in names:
                yield None, False
            else:
                yield conn, 'search' in names
        finally:
            conn.close()
        return

    _private_dir(_adhoc_root())
    if not db.exists():
        try:   # create it 0600 before SQLite ever opens it
            os.close(os.open(db, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
    if os.name == 'posix' and db.stat().st_mode & 0o077:
        os.chmod(db, 0o600)
    conn = sqlite3.connect(str(db), timeout=timeout, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f'PRAGMA busy_timeout = {int(timeout * 1000)}')
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('BEGIN IMMEDIATE')
        # Schema versions. Version 1 is created with CREATE IF NOT EXISTS; any
        # future version needs real ALTER/migration steps here, because
        # IF NOT EXISTS leaves an existing older table as it is.
        if conn.execute('PRAGMA user_version').fetchone()[0] < _ADHOC_SCHEMA_VERSION:
            cols = {r[1] for r in conn.execute('PRAGMA table_info(scripts)')}
            if cols and 'filename' not in cols:
                raise TINAError(f'{db} has a pre-release layout; move it aside and retry')
            for stmt in _ADHOC_SCHEMA:
                conn.execute(stmt)
            conn.execute(f'PRAGMA user_version = {_ADHOC_SCHEMA_VERSION}')
        has_fts = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'search'").fetchone()
        if not has_fts:   # also retried later, in case this Python gained FTS5
            try:
                conn.execute(_ADHOC_FTS)
                has_fts = True
                for (h,) in conn.execute('SELECT hash FROM scripts').fetchall():
                    _refresh_search(conn, True, h)
            except sqlite3.OperationalError as exc:
                if 'no such module' not in str(exc):   # only "built without FTS5" is tolerated
                    raise
        yield conn, bool(has_fts)
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise
    finally:
        conn.close()


def _mask_secrets(text: str, mode: str = 'data') -> tuple[str, int]:
    """Private. Mask secret-shaped values in text. Returns (text, n masked).

    Idempotent: masking an already-masked text changes nothing, so a stored
    copy keeps its hash. `mode` is 'data' (default: intents, keywords, data
    files), 'shell' or 'code'; see _text_mode.
    """
    if mode not in ('data', 'shell', 'code'):
        raise ValueError(f'unknown masking mode {mode!r}')
    count = 0
    for pattern, repl, scope in _CONTENT_SECRET_PATTERNS:
        if scope != 'all' and scope != mode:
            continue

        def sub(m, repl=repl):
            nonlocal count
            out = repl(m)
            if out != m.group(0):
                count += 1
            return out
        text = pattern.sub(sub, text)
    return text, count


def _norm(word: str) -> str:
    """Private. Light stemming so 'renaming', 'renamed', 'renames' meet 'rename'
    (prefix matching in _kw_match bridges the rest)."""
    w = word.lower()
    if len(w) >= 6 and w.endswith('ing'):
        return w[:-3]
    if len(w) >= 5 and w.endswith('ies'):
        return w[:-3] + 'y'
    if len(w) >= 5 and w.endswith('ed'):
        return w[:-2]
    if len(w) >= 4 and w.endswith('s') and not w.endswith(('ss', 'us', 'is')):
        return w[:-1]
    return w


def _raw_tokens(text: str) -> list[str]:
    """Private. Lower-cased word tokens minus stopwords, in order, de-duplicated.
    Two-letter words (db, go, pr, ai) count; masked values do not."""
    seen, out = set(), []
    for tok in _TOKEN.findall(text.replace(_REDACTED, ' ').lower()):
        if tok in _STOPWORDS or len(tok) < 2:
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _terms(text: str) -> list[str]:
    """Private. Normalised search terms of `text`, in order, de-duplicated."""
    seen, out = set(), []
    for tok in _raw_tokens(text):
        t = _norm(tok)
        if t not in seen and t not in _STOPWORDS:
            seen.add(t)
            out.append(t)
    return out


def _kw_match(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def _overlap(query_terms: Iterable[str], kw_terms: set[str]) -> int:
    return sum(1 for q in query_terms if any(_kw_match(q, k) for k in kw_terms))


def _clean_keywords(keywords: Sequence[str] | str | None) -> list[str]:
    """Private. 'a, b' or ['a', 'B c'] -> ['a', 'b-c']; secret-looking ones dropped."""
    if keywords is None:
        return []
    if isinstance(keywords, str):
        keywords = keywords.split(',')
    out: list[str] = []
    for k in keywords:
        k = re.sub(r'\s+', '-', str(k).strip().lower())
        if k and k not in out and _mask_secrets(k)[1] == 0:
            out.append(k)
    return out


def _keyword_terms(keywords: Iterable[str]) -> set[str]:
    terms: set[str] = set()
    for k in keywords:
        terms.update(_terms(k.replace('-', ' ')))
    return terms


def _shebang_cmd(text: str) -> list[str] | None:
    """Private. '#!/usr/bin/env python3' -> ['python3'];
    '#!/usr/bin/env -S python3 -X dev' -> ['python3', '-X', 'dev'];
    '#!/bin/bash -e' -> ['/bin/bash', '-e']."""
    if not text.startswith('#!'):
        return None
    line = text[2:].splitlines()[0] if text[2:].strip() else ''
    parts = line.split()
    if parts and os.path.basename(parts[0]) == 'env':
        rest = parts[1:]
        # skip env's own options and VAR=value assignments, up to the command
        while rest and (rest[0].startswith('-') or
                        ('=' in rest[0] and not rest[0].startswith('/'))):
            rest = rest[2:] if rest[0] in ('-u', '--unset', '-C', '--chdir') else rest[1:]
        parts = rest
    return parts or None


def _language(path: Path, text: str) -> str:
    cmd = _shebang_cmd(text)
    if cmd:
        return _resolve_program(cmd) or 'unknown'
    return _EXT_LANG.get(path.suffix.lower(), 'unknown')


def _interpreter_for(path: Path, text: str, interpreter: str | Sequence[str] | None) -> list[str]:
    """Private. How to run a script file: explicit interpreter, else its
    shebang, else its extension, else the file itself if executable."""
    import shlex
    if interpreter:
        return shlex.split(interpreter) if isinstance(interpreter, str) else list(interpreter)
    cmd = _shebang_cmd(text)
    if cmd:
        return cmd
    lang = _EXT_LANG.get(path.suffix.lower())
    if lang:
        return list(_LANG_CMD[lang])
    if os.access(path, os.X_OK):
        return []
    raise ValueError(f'cannot tell how to run {path}: no shebang and no known extension '
                     '(pass interpreter=, or --interpreter on the CLI)')


def _session_id() -> str:
    return os.environ.get('TINA_SESSION_ID') or os.environ.get('CLAUDE_CODE_SESSION_ID') or ''


def _project_dir(start: str | os.PathLike | None) -> str:
    """Private. The enclosing git work tree of `start` (default cwd), else `start`."""
    p = Path(start or os.getcwd()).resolve()
    for d in (p, *p.parents):
        if (d / '.git').exists():
            return str(d)
    return str(p)


def _write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Private. Write `data` to `path` atomically; the temp file is unique per
    call (mkstemp), created 0600, then given `mode`."""
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
        if mode != 0o600:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _stored_matches(ref: str) -> list[Path]:
    """Private. Stored script files whose hash starts with `ref`."""
    d = _scripts_dir()
    if not d.is_dir():
        return []
    return sorted(p for p in d.glob(f'{ref}*') if p.is_file() and not p.name.startswith('.'))


def _resolve_stored(ref: str) -> Path:
    """Private. A full hash or unique 6+ hex prefix -> the stored file. Needs
    only the file system, so a locked or broken database cannot stop a run."""
    ref = str(ref).strip().lower()
    if not _HASH_REF.fullmatch(ref):
        raise TINAError(f"'{ref}' is not a stored-script hash (6+ hex characters)")
    files = _stored_matches(ref)
    hashes = {p.name[:64] for p in files}
    if not hashes:
        raise TINAError(f'no stored script matches {ref}')
    if len(hashes) > 1:
        raise TINAError(f'{ref} matches more than one stored script; give more characters')
    return files[0]


def _pick_stored(files_hash: Path, filename: str | None) -> Path:
    """Private. Prefer the file name the index records (the same content may
    exist under two suffixes if the index was ever lost)."""
    if filename:
        indexed = files_hash.parent / filename
        if indexed.is_file():
            return indexed
    return files_hash


def _script_keywords(conn, h: str) -> list[str]:
    return [r['keyword'] for r in conn.execute(
        'SELECT keyword FROM keywords WHERE hash = ? ORDER BY source, rowid', (h,))]


def _add_keywords(conn, h: str, keywords, intent: str) -> None:
    """Private. Agent keywords first (displacing derived ones, never past
    _MAX_KEYWORDS); then top up from the intent so every script has 3+."""
    have = _script_keywords(conn, h)
    for k in _clean_keywords(keywords):
        if k in have:
            conn.execute("UPDATE keywords SET source = 'agent' WHERE hash = ? AND keyword = ?",
                         (h, k))
            continue
        if len(have) >= _MAX_KEYWORDS:
            auto = conn.execute("SELECT keyword FROM keywords WHERE hash = ? AND source = 'auto' "
                                'ORDER BY rowid DESC LIMIT 1', (h,)).fetchone()
            if auto is None:
                break   # full of agent keywords already
            conn.execute('DELETE FROM keywords WHERE hash = ? AND keyword = ?', (h, auto[0]))
            have.remove(auto[0])
        conn.execute("INSERT INTO keywords (hash, keyword, source) VALUES (?, ?, 'agent')", (h, k))
        have.append(k)
    if len(have) < 3:
        for k in _raw_tokens(intent):
            if len(have) >= _AUTO_KEYWORDS:
                break
            if k not in have:
                conn.execute("INSERT OR IGNORE INTO keywords (hash, keyword, source) "
                             "VALUES (?, ?, 'auto')", (h, k))
                have.append(k)


def _refresh_search(conn, has_fts: bool, h: str) -> None:
    """Private. Re-index one script: every intent ever recorded, plus keywords."""
    if not has_fts:
        return
    intents = [r[0] for r in conn.execute(
        'SELECT intent FROM scripts WHERE hash = ? UNION '
        'SELECT DISTINCT intent FROM runs WHERE hash = ? AND intent IS NOT NULL', (h, h))]
    conn.execute('DELETE FROM search WHERE hash = ?', (h,))
    conn.execute('INSERT INTO search (hash, intents, keywords) VALUES (?, ?, ?)',
                 (h, '\n'.join(intents), ' '.join(k.replace('-', ' ')
                                                  for k in _script_keywords(conn, h))))


def _all_keyword_terms(conn) -> dict[str, set[str]]:
    by_hash: dict[str, list[str]] = {}
    for r in conn.execute('SELECT hash, keyword FROM keywords'):
        by_hash.setdefault(r['hash'], []).append(r['keyword'])
    return {h: _keyword_terms(kws) for h, kws in by_hash.items()}


def _similar(conn, h: str, terms: Iterable[str], limit: int = 3) -> list[dict]:
    """Private. Other stored scripts sharing 2+ keyword terms with `terms`."""
    terms = list(terms)
    scored = []
    for other, kw in _all_keyword_terms(conn).items():
        if other == h:
            continue
        n = _overlap(terms, kw)
        if n >= 2:
            scored.append((n, other))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for n, other in scored[:limit]:
        row = conn.execute('SELECT intent FROM scripts WHERE hash = ?', (other,)).fetchone()
        out.append({'hash': other, 'intent': row['intent'] if row else '',
                    'keywords': _script_keywords(conn, other), 'shared_keywords': n})
    return out


def _record_event(conn, has_fts, h, kind, intent, project, session, arguments=None,
                  result: ProcessResult | None = None) -> None:
    conn.execute(
        'INSERT INTO runs (hash, kind, at, intent, project, session, arguments, exit_code, '
        'succeeded, timed_out, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (h, kind, _iso(_utcnow()), intent, project, session, arguments,
         None if result is None else result.exit_code,
         None if result is None else int(result.succeeded),
         None if result is None else int(result.timed_out),
         None if result is None else result.duration_ms))
    conn.execute('UPDATE scripts SET last_seen = ? WHERE hash = ?', (_iso(_utcnow()), h))
    _refresh_search(conn, has_fts, h)


def _prepare_script(source: Path, text: str,
                    interpreter: str | Sequence[str] | None = None) -> tuple:
    """Private. Mask and content-address a script: (language, data, hash, n).
    Done BEFORE the write transaction, so slow masking never holds the lock.
    An explicit interpreter can only make masking stricter."""
    import hashlib
    import shlex
    language = _language(source, text)
    program = None
    if interpreter:   # may only tighten masking (see _text_mode)
        argv = shlex.split(interpreter) if isinstance(interpreter, str) else list(interpreter)
        program = _resolve_program(argv) or 'unknown'
    masked_text, n_masked = _mask_secrets(text, _text_mode(source, text, language, program))
    data = masked_text.encode('utf-8', 'surrogateescape')
    return language, data, hashlib.sha256(data).hexdigest(), n_masked


def _store_script(conn, has_fts, source: Path, text: str, intent: str,
                  keywords: Sequence[str] | str | None, prepared: tuple) -> AdhocScript:
    """Private. Write and index one prepared script. Records no event. Runs
    inside the caller's IMMEDIATE transaction, so the read of `existing` and
    the insert cannot race another writer."""
    language, data, h, n_masked = prepared
    existing = conn.execute('SELECT * FROM scripts WHERE hash = ?', (h,)).fetchone()
    if existing is not None:
        filename = existing['filename']
    else:
        filename = h + (source.suffix or _LANG_EXT.get(language, ''))
    target = _scripts_dir(create=True) / filename
    if not target.exists():
        # An executable with no shebang or known extension stays runnable by hash.
        runnable = (not _shebang_cmd(text) and source.suffix.lower() not in _EXT_LANG
                    and os.access(source, os.X_OK))
        _write_private(target, data, 0o700 if runnable else 0o600)

    now = _iso(_utcnow())
    if existing is None:
        conn.execute('INSERT OR IGNORE INTO scripts (hash, filename, language, intent, '
                     'source_path, masked, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                     (h, filename, language, intent, str(source), n_masked, now, now))
    _add_keywords(conn, h, keywords, intent)
    _refresh_search(conn, has_fts, h)
    kws = _script_keywords(conn, h)
    row = conn.execute('SELECT * FROM scripts WHERE hash = ?', (h,)).fetchone()
    return AdhocScript(h, str(target), row['language'], row['intent'], kws, row['masked'],
                       existing is None, _similar(conn, h, _keyword_terms(kws) | set(_terms(intent))),
                       row['superseded_by'])


def _read_script(path: Path) -> str:
    # surrogateescape: non-UTF-8 bytes survive the round trip unchanged.
    return path.read_bytes().decode('utf-8', 'surrogateescape')


def save_adhoc_script(script_path: str | os.PathLike, intent: str,
                      keywords: Sequence[str] | str | None = None) -> AdhocScript:
    """Keep an ad hoc script in the store, with the intent behind it.

    Lifecycle Stage 0. The script is copied to ~/.tina/scripts/adhoc/ under
    its SHA-256 (identical scripts are stored once), secret-shaped values are
    masked in the copy, and the intent and keywords are indexed so a later
    session can find it with find_adhoc_scripts. Each save is recorded as one
    use, so the same script saved from several sessions shows up in
    get_adhoc_candidates. Use invoke_adhoc_script instead when you are about
    to run the script anyway: it saves and runs in one step.

    Keywords are the search handle: pass 3-6 that a later agent would search
    for, reusing keywords already seen in find_adhoc_scripts results so the
    vocabulary converges. Agent keywords displace derived ones; a script
    never carries more than 6. With none given, up to 4 come from the intent.

    Args:
        script_path: The script file to keep.
        intent: One line saying what the script does and why it was written.
        keywords: List or comma-separated string.

    Returns:
        AdhocScript: hash, stored path, language, keywords, how many secrets
        were masked, whether it was new, up to 3 similar stored scripts, and
        superseded_by if it has been replaced.

    Raises:
        TINAError: the script file does not exist.
        ValueError: intent is empty.
        sqlite3.Error: the store could not be written (locked past
            $TINA_DB_TIMEOUT seconds, read-only, disk full).

    Example:
        >>> s = tina.save_adhoc_script('/tmp/dedupe.py', 'dedupe photos by perceptual hash',
        ...                            keywords=['dedupe', 'photo', 'perceptual-hash'])
        >>> s.hash[:12], s.is_new, s.similar
    """
    if not isinstance(intent, str) or not intent.strip():
        raise ValueError('intent must be a non-empty one-line description')
    source = Path(script_path).expanduser().resolve()
    if not source.is_file():
        raise TINAError(f'script not found: {script_path}')
    intent, _ = _mask_secrets(intent.strip())
    write_log('save_adhoc_script', 'started', parameters={'script_path': str(source), 'intent': intent})
    t0 = time.perf_counter()
    try:
        text = _read_script(source)
        prepared = _prepare_script(source, text)
        with _adhoc_db() as (conn, has_fts):
            stored = _store_script(conn, has_fts, source, text, intent, keywords, prepared)
            _record_event(conn, has_fts, stored.hash, 'save', intent, _project_dir(None),
                          _session_id())
    except Exception as exc:
        write_log('save_adhoc_script', 'failed', parameters={'script_path': str(source)},
                  duration_ms=(time.perf_counter() - t0) * 1000.0, error_message=str(exc))
        raise
    write_log('save_adhoc_script', 'succeeded', parameters={'script_path': str(source)},
              duration_ms=(time.perf_counter() - t0) * 1000.0,
              data={'hash': stored.hash, 'is_new': stored.is_new, 'masked': stored.masked})
    return stored


def invoke_adhoc_script(script: str | os.PathLike, intent: str | None = None,
                        argument_list: Sequence[str] = (), *,
                        keywords: Sequence[str] | str | None = None,
                        interpreter: str | Sequence[str] | None = None,
                        working_directory: str | None = None,
                        timeout_seconds: float = 300,
                        success_exit_codes: Sequence[int] | int = (0,)) -> AdhocRun:
    """Run an ad hoc script through invoke_process and keep it in the store.

    Lifecycle Stage 0: the default way to run a throwaway script. `script` is
    either a file path or the hash (or a unique 6+ character prefix) of a
    stored script.

    - **A path:** the ORIGINAL file is run, so masking never changes what
      runs; then the script is saved (as save_adhoc_script). `intent` is
      required.
    - **A hash:** the stored copy is run. This is reuse, and it is what moves
      a script toward graduation. Warnings are added if secrets were masked
      in the copy (it may need them back) or if the script was superseded.

    The interpreter is `interpreter` if given, else the script's shebang,
    else one implied by its extension (.py -> python3, .sh -> bash, ...),
    else the file itself if executable. Every run is recorded with its
    intent, project (git work tree), session and outcome.

    Capture never delays or breaks the run: the script runs first and the
    store is written afterwards; if that fails, `capture_error` says why.
    Running by hash needs only the stored file, not the database.

    Args:
        script: Path to a script, or a stored script's hash/prefix.
        intent: What this run is for. Required for a path; for a hash it
            defaults to the stored intent. Recorded per run, and searchable.
        argument_list: Arguments passed to the script.
        keywords: As for save_adhoc_script; added to the script's keywords.
        interpreter: Command to run the script with, e.g. 'python3' or
            ['uv', 'run'].
        working_directory: Directory to run in (default: current).
        timeout_seconds: Hard timeout; the process tree is killed after it.
        success_exit_codes: Exit codes that count as success.

    Returns:
        AdhocRun: hash, stored script, the ProcessResult, succeeded,
        capture_error and warnings.

    Raises:
        TINAError: no such file and no stored script matches `script`, or
            the interpreter is not found.
        ValueError: a path was given without an intent, or there is no way
            to tell how to run the script.

    Example:
        >>> r = tina.invoke_adhoc_script('/tmp/dedupe.py', 'dedupe holiday photos',
        ...                              ['~/Pictures/2026'], keywords='dedupe,photo')
        >>> r.succeeded, r.hash[:12], r.process.stdout
        >>> tina.invoke_adhoc_script(r.hash[:12], argument_list=['~/Pictures/2025'])
    """
    args = [str(a) for a in _as_list(argument_list)]
    session, project = _session_id(), _project_dir(working_directory)
    capture_error: str | None = None
    warnings_: list[str] = []
    given_intent = (_mask_secrets(intent.strip())[0]
                    if isinstance(intent, str) and intent.strip() else None)
    path = Path(script).expanduser()
    by_path = path.is_file()

    if by_path:
        if given_intent is None:
            raise ValueError('intent is required when running a script by path')
        run_file = path.resolve()
        h = None
    else:
        if not _HASH_REF.fullmatch(str(script).strip().lower()):
            raise TINAError(f'no such script file, and not a stored-script hash: {script}')
        run_file = _resolve_stored(str(script))
        h = run_file.name[:64]
    text = _read_script(run_file)
    cmd = _interpreter_for(run_file, text, interpreter)

    stored_intent = None
    if not by_path:
        row = None
        try:   # read-only, best effort, and quick: the run does not wait on it
            with _adhoc_db(write=False, timeout=0.25) as (conn, _fts):
                row = conn.execute('SELECT intent, superseded_by, masked, filename FROM scripts '
                                   'WHERE hash = ?', (h,)).fetchone() if conn is not None else None
        except Exception as exc:
            capture_error = f'could not read the store: {exc}'
        if row is not None:
            stored_intent = row['intent']
            picked = _pick_stored(run_file, row['filename'])
            if picked != run_file:
                run_file = picked
                text = _read_script(run_file)
                cmd = _interpreter_for(run_file, text, interpreter)
            masked = row['masked'] > 0
            if row['superseded_by']:
                warnings_.append(f"superseded by {row['superseded_by']}: use that instead")
        else:   # no index to ask: fall back to looking at the copy itself
            masked = _REDACTED in text
        if masked:
            warnings_.append('secret(s) were masked in this stored copy; '
                             'it may need them restored before it works')
    run_intent = given_intent or stored_intent or ''

    write_log('invoke_adhoc_script', 'started',
              parameters={'script': str(script), 'hash': h or '', 'intent': run_intent})
    t0 = time.perf_counter()
    exe, pre = (cmd[0], cmd[1:]) if cmd else (str(run_file), [])
    argv = pre + ([str(run_file)] if cmd else []) + args
    try:
        result = invoke_process(exe, argv, working_directory=working_directory,
                                timeout_seconds=timeout_seconds,
                                success_exit_codes=success_exit_codes)
    except BaseException as exc:
        write_log('invoke_adhoc_script', 'failed', parameters={'hash': h or ''},
                  duration_ms=(time.perf_counter() - t0) * 1000.0, error_message=str(exc))
        raise

    stored: AdhocScript | None = None
    try:   # after the run, in one transaction: capture can no longer affect it
        prepared = _prepare_script(run_file, text, interpreter)   # masking stays outside the lock
        with _adhoc_db() as (conn, has_fts):
            known = h is not None and conn.execute(
                'SELECT 1 FROM scripts WHERE hash = ?', (h,)).fetchone() is not None
            if by_path or not known:   # a new script, or a stored file the index lost
                stored = _store_script(conn, has_fts, run_file, text,
                                       run_intent or '(no intent recorded)', keywords, prepared)
            else:
                _add_keywords(conn, h, keywords, run_intent)
                row = conn.execute('SELECT * FROM scripts WHERE hash = ?', (h,)).fetchone()
                stored = AdhocScript(h, str(run_file), row['language'], row['intent'],
                                     _script_keywords(conn, h), row['masked'], False, [],
                                     row['superseded_by'])
            h = stored.hash
            _record_event(conn, has_fts, h, 'run', run_intent, project, session,
                          ' '.join(_redact_args(args)), result)
    except Exception as exc:   # never let capture break the run
        capture_error = f'could not record the run: {exc}'
        if by_path:
            stored = None

    write_log('invoke_adhoc_script', 'succeeded' if result.succeeded else 'failed',
              parameters={'hash': h or ''}, duration_ms=(time.perf_counter() - t0) * 1000.0,
              error_message=None if result.succeeded else
              ('timed out' if result.timed_out else f'exit code {result.exit_code}'),
              data={'capture_error': capture_error} if capture_error else None)
    return AdhocRun(h, stored, result, result.succeeded, capture_error, warnings_)


def set_adhoc_superseded(ref: str, superseded_by: str | None) -> dict:
    """Mark a stored script as replaced, so it stops competing with its replacement.

    Use it when a script graduates (by: 'tina.<function>' or 'skill:<name>')
    or when a better, more generic script replaces it (by: the new hash).
    A superseded script sorts last in find_adhoc_scripts, warns when run by
    hash, and is never a candidate. Pass superseded_by=None to clear it.

    Args:
        ref: The script's hash, or a unique prefix of 6+ hex characters.
        superseded_by: What replaces it, or None to clear.

    Returns:
        dict with hash and superseded_by.

    Raises:
        TINAError: nothing matches `ref` (or a hash given as `superseded_by`),
            or a prefix is ambiguous.
        ValueError: a script named as its own replacement.

    Example:
        >>> tina.set_adhoc_superseded('3f9a1c2b7d10', 'tina.convert_gpx')
    """
    h = _resolve_stored(ref).name[:64]
    by = (superseded_by or '').strip() or None
    if by and _HASH_REF.fullmatch(by.lower()):   # another stored script: must exist
        by = _resolve_stored(by).name[:64]
        if by == h:
            raise ValueError('a script cannot supersede itself')
    write_log('set_adhoc_superseded', 'started', parameters={'hash': h, 'superseded_by': by or ''})
    t0 = time.perf_counter()
    try:
        with _adhoc_db() as (conn, _fts):
            if conn.execute('SELECT 1 FROM scripts WHERE hash = ?', (h,)).fetchone() is None:
                raise TINAError(f'{h[:12]} is stored but not indexed; run it once first')
            conn.execute('UPDATE scripts SET superseded_by = ? WHERE hash = ?', (by, h))
    except Exception as exc:
        write_log('set_adhoc_superseded', 'failed', parameters={'hash': h},
                  duration_ms=(time.perf_counter() - t0) * 1000.0, error_message=str(exc))
        raise
    write_log('set_adhoc_superseded', 'succeeded', parameters={'hash': h},
              duration_ms=(time.perf_counter() - t0) * 1000.0)
    return {'hash': h, 'superseded_by': by}


def _usage_stats(conn) -> dict[str, dict]:
    """Private. Per script: uses (saves + successful runs), named sessions,
    projects, last use. A use with no session id counts as a use, not a session."""
    stats: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT hash, session, project, at FROM runs "
            "WHERE kind = 'save' OR (kind = 'run' AND succeeded = 1)"):
        s = stats.setdefault(r['hash'], {'uses': 0, 'sessions': set(), 'projects': set(),
                                         'last_used': ''})
        s['uses'] += 1
        if r['session']:
            s['sessions'].add(r['session'])
        if r['project']:
            s['projects'].add(r['project'])
        s['last_used'] = max(s['last_used'], r['at'])
    return stats


def _tool_index() -> list[tuple[str, str, str, set[str]]]:
    """Private. What already exists and should win over a throwaway script:
    exported TINA functions and user-installed Claude skills (~/.claude/skills;
    plugin skills are not indexed).
    Returns (kind, name, summary, name_terms, all_terms)."""
    tools = []
    for name in __all__:
        if 'adhoc' in name:
            continue   # the store's own plumbing is not a capability
        doc = (getattr(sys.modules[__name__], name).__doc__ or '').strip().splitlines()
        summary = doc[0] if doc else ''
        tools.append(('function', f'tina.{name}', summary, set(_terms(name.replace('_', ' '))),
                      set(_terms(name.replace('_', ' ') + ' ' + summary))))
    skills = Path.home() / '.claude' / 'skills'
    if skills.is_dir():
        for md in sorted(skills.glob('*/SKILL.md')):
            try:
                head = md.read_text(encoding='utf-8', errors='replace')[:4000]
            except OSError:
                continue
            name = re.search(r'(?m)^name:\s*(.+)$', head)
            desc = re.search(r'(?m)^description:[ \t]*(.*)$', head)
            n = (name.group(1).strip().strip('"\'') if name else md.parent.name)
            d = desc.group(1).strip().strip('"\'') if desc else ''
            if desc and d in ('>', '|', '>-', '|-', '>+', '|+', ''):   # folded/literal block
                block = re.match(r'((?:[ \t]+.*\n?)+)', head[desc.end() + 1:])
                d = ' '.join(block.group(1).split()) if block else ''
            tools.append(('skill', n, d[:200], set(_terms(n.replace('-', ' '))),
                          set(_terms(n.replace('-', ' ') + ' ' + d))))
    return tools


def find_adhoc_scripts(query: str, limit: int = 10) -> list[AdhocMatch]:
    """Search what already exists before writing a new script.

    Searches three things and ranks them in this order:

    1. **TINA functions and installed skills** (up to 3) whose names and
       descriptions match most of the query (60%+ of its words). Each goes
       ahead of any script it matches at least as well as. Consider these
       before a script.
    2. **Stored ad hoc scripts**, keyword-first: query terms are matched
       against each script's keywords (light stemming and prefix matching,
       so 'renaming' meets 'rename'), ranked by hits; FTS5 (bm25) over every
       intent recorded for a script fills in matches the keywords missed;
       ties go to the more-used script.
    3. Superseded scripts last, with what replaced them.

    Synonyms do not match ('duplicate' will not find 'dedupe'): try a second
    phrasing. Read a script hit with get_adhoc_script before reusing it.

    Pure getter: writes no log events, and never writes the store.

    Args:
        query: What you are about to write, in plain words.
        limit: Most results to return.

    Returns:
        list[AdhocMatch], best first: kind, hash, intent, keywords, language,
        path, keyword_hits, uses, sessions, last_used, superseded_by.

    Raises:
        ValueError: the query has no searchable words.

    Example:
        >>> for m in tina.find_adhoc_scripts('find duplicate images'):
        ...     print(m.kind, m.hash[:12] or m.path, m.keyword_hits, m.intent)
    """
    terms = _terms(query or '')
    if not terms:
        raise ValueError('query has no searchable words')
    import math
    need = len(terms) if len(terms) <= 2 else max(2, math.ceil(0.6 * len(terms)))
    tools = []
    for kind, name, summary, name_terms, all_terms in _tool_index():
        n = _overlap(terms, all_terms)
        if n >= need:   # ties go to the tool whose NAME matches more of the query
            tools.append((n, _overlap(terms, name_terms), kind, name, summary))
    tools.sort(key=lambda t: (-t[0], -t[1], t[2], t[3]))
    tool_hits = [AdhocMatch(kind, '', summary, [], 'python' if kind == 'function' else 'skill',
                            name, n, 0, 0, '')
                 for n, _named, kind, name, summary in tools[:_MAX_TOOL_HITS]]
    out: list[AdhocMatch] = []

    with _adhoc_db(write=False) as (conn, has_fts):
        if conn is None:
            return tool_hits[:max(0, int(limit))]
        kw_hits = {h: _overlap(terms, kw) for h, kw in _all_keyword_terms(conn).items()}
        rank: dict[str, float] = {}
        if has_fts:
            # Every token is [a-z0-9+#] and quoted, so FTS5 syntax cannot leak in.
            match = ' OR '.join(f'"{t}"*' for t in _raw_tokens(query))
            for r in conn.execute('SELECT hash, bm25(search, 0.0, 1.0, 4.0) AS rank '
                                  'FROM search WHERE search MATCH ? ORDER BY rank LIMIT 200',
                                  (match,)):
                rank[r['hash']] = r['rank']
        stats = _usage_stats(conn)
        rows = {r['hash']: r for r in conn.execute('SELECT * FROM scripts')}
        hits = [h for h in set(rank) | {h for h, n in kw_hits.items() if n > 0} if h in rows]
        hits.sort(key=lambda h: (bool(rows[h]['superseded_by']), -kw_hits.get(h, 0),
                                 rank.get(h, float('inf')), -stats.get(h, {}).get('uses', 0), h))
        sdir = _scripts_dir()
        for h in hits:
            row, s = rows[h], stats.get(h, {})
            out.append(AdhocMatch('script', h, row['intent'], _script_keywords(conn, h),
                                  row['language'], str(sdir / row['filename']), kw_hits.get(h, 0),
                                  s.get('uses', 0), len(s.get('sessions', ())),
                                  s.get('last_used', ''), row['superseded_by']))
    # A tool goes ahead of every script it matches at least as well as (ties
    # go to the tool); a superseded script never outranks a tool.
    merged: list[AdhocMatch] = []
    pending = list(tool_hits)
    for m in out:
        hits = 0 if m.superseded_by else m.keyword_hits
        while pending and pending[0].keyword_hits >= hits:
            merged.append(pending.pop(0))
        merged.append(m)
    merged.extend(pending)
    return merged[:max(0, int(limit))]


def get_adhoc_script(ref: str) -> dict:
    """Return one stored script: its record, keywords, every use, and its code.

    Read a hit this way before reusing it: it may have hard-coded paths, or
    masked secrets that need restoring. Pure getter: writes nothing.

    Args:
        ref: The script's hash, or a unique prefix of 6+ hex characters.

    Returns:
        dict with hash, path, language, intent, keywords, masked,
        superseded_by, source_path, first_seen, last_seen, runs (oldest
        first) and code.

    Raises:
        TINAError: nothing matches, or the prefix is ambiguous.

    Example:
        >>> s = tina.get_adhoc_script('3f9a1c2b7d10')
        >>> print(s['code']); [r['intent'] for r in s['runs']]
    """
    path = _resolve_stored(ref)
    h = path.name[:64]
    code = _read_script(path)
    info = {'hash': h, 'path': str(path), 'language': _language(path, code), 'intent': '',
            'keywords': [], 'masked': code.count(_REDACTED), 'superseded_by': None,
            'source_path': None, 'first_seen': None, 'last_seen': None, 'runs': []}
    with _adhoc_db(write=False) as (conn, _fts):
        row = conn.execute('SELECT * FROM scripts WHERE hash = ?', (h,)).fetchone() \
            if conn is not None else None
        if row is not None:
            info.update({k: row[k] for k in ('language', 'intent', 'masked', 'superseded_by',
                                             'source_path', 'first_seen', 'last_seen')})
            info['keywords'] = _script_keywords(conn, h)
            info['runs'] = [dict(r) for r in conn.execute(
                'SELECT kind, at, intent, project, session, arguments, exit_code, succeeded, '
                'timed_out, duration_ms FROM runs WHERE hash = ? ORDER BY id', (h,))]
    info['code'] = code
    return info


def get_adhoc_candidates(min_sessions: int = 2, min_uses: int = 3) -> list[dict]:
    """List stored scripts whose reuse says they may deserve the relay.

    A script qualifies when it was used (saved, or run successfully) in at
    least `min_sessions` distinct named sessions, or at least `min_uses`
    times in all. Near-duplicates count together: scripts whose keyword sets
    largely agree (2+ shared terms and Jaccard >= 0.4) form a family, so the
    same idea rewritten in several sessions qualifies even though every copy
    has a different hash. Each family is listed once, under its most-used
    member, with the rest in `related`; a family of 3+ is flagged for
    consolidation into one generic script. Superseded scripts and scripts
    that never succeeded do not qualify.

    A candidate is a prompt to offer Stage 1 -> 2 (`tina scaffold`), not a
    graduation in itself. Pure getter: writes nothing.

    Args:
        min_sessions: Distinct sessions (own or family) needed to qualify.
        min_uses: Total uses of the script itself needed to qualify.

    Returns:
        list[dict], strongest first: hash, intent, keywords, path, uses,
        sessions, projects, family_sessions, related (hashes), last_used,
        reason.

    Example:
        >>> for c in tina.get_adhoc_candidates():
        ...     print(c['hash'][:12], c['reason'], c['intent'])
    """
    with _adhoc_db(write=False) as (conn, _fts):
        if conn is None:
            return []
        kw = _all_keyword_terms(conn)
        stats = _usage_stats(conn)
        rows = {r['hash']: r for r in conn.execute(
            'SELECT * FROM scripts WHERE superseded_by IS NULL')}
        keywords = {h: _script_keywords(conn, h) for h in rows}
    sdir = _scripts_dir()
    empty = {'uses': 0, 'sessions': set(), 'projects': set(), 'last_used': ''}
    qualified = []
    for h, row in rows.items():
        s = stats.get(h, empty)
        if s['uses'] == 0:
            continue   # never succeeded: not evidence of anything
        mine = kw.get(h, set())
        related = []
        for other in rows:
            theirs = kw.get(other, set())
            if other == h or not mine or not theirs or stats.get(other, empty)['uses'] == 0:
                continue
            shared = min(sum(1 for a in mine if any(_kw_match(a, b) for b in theirs)),
                         sum(1 for b in theirs if any(_kw_match(a, b) for a in mine)))
            if shared >= 2 and shared / len(mine | theirs) >= 0.4:
                related.append(other)
        family = set(s['sessions'])
        for other in related:
            family |= stats.get(other, empty)['sessions']
        reasons = []
        if len(s['sessions']) >= min_sessions:
            reasons.append(f"used in {len(s['sessions'])} sessions")
        elif related and len(family) >= min_sessions:
            reasons.append(f'family used in {len(family)} sessions')
        if s['uses'] >= min_uses:
            reasons.append(f"used {s['uses']} times")
        if not reasons:
            continue
        if len(related) >= 2:
            reasons.append(f'{len(related) + 1} near-duplicates: consolidate into one '
                           'generic script')
        qualified.append({'hash': h, 'intent': row['intent'], 'keywords': keywords[h],
                          'path': str(sdir / row['filename']), 'uses': s['uses'],
                          'sessions': len(s['sessions']), 'projects': len(s['projects']),
                          'family_sessions': len(family), 'related': sorted(related),
                          'last_used': s['last_used'], 'reason': '; '.join(reasons)})
    qualified.sort(key=lambda c: (-c['uses'], -c['sessions'], c['hash']))
    out, listed = [], set()
    for c in qualified:   # one entry per family, under its most-used member
        if c['hash'] in listed:
            continue
        listed.add(c['hash'])
        listed.update(c['related'])
        out.append(c)
    out.sort(key=lambda c: (-c['family_sessions'], -c['uses'], c['hash']))
    return out


# ============================================================================
# CLI — the bash-facing front door (bin/tina wraps this)
# ============================================================================

def _to_jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj))
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, datetime):
        return _iso(obj)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def _print_json(obj: Any) -> None:
    print(json.dumps(_to_jsonable(obj), indent=2, ensure_ascii=False))


def _cmd_from_spec(spec: dict) -> tuple[str, list[str]]:
    """'cmd' is an argv list, or a string run by /bin/sh -c."""
    cmd = spec.get('cmd')
    if isinstance(cmd, str):
        return ('sh', ['-c', cmd])
    if isinstance(cmd, list) and cmd:
        return (str(cmd[0]), [str(a) for a in cmd[1:]])
    raise ValueError(f"step/job '{spec.get('name')}' needs 'cmd' (argv list or shell string)")


def _load_spec(path: str, key: str) -> list[dict]:
    text = sys.stdin.read() if path == '-' else Path(path).read_text(encoding='utf-8')
    spec = json.loads(text)
    if isinstance(spec, dict):
        if key not in spec:
            raise ValueError(f'spec object needs a "{key}" list (got keys: {sorted(spec)})')
        spec = spec[key]
    if not isinstance(spec, list) or not spec:
        raise ValueError('spec must be a non-empty JSON list of objects')
    if not all(isinstance(x, dict) for x in spec):
        raise ValueError('every spec entry must be a JSON object')
    return spec


def _cli_job(file_path: str, args: list[str], timeout: float, ok_codes: list[int]) -> dict:
    """Private. A `tina parallel` job: one process call; a failed call raises."""
    r = invoke_process(file_path, args, timeout_seconds=timeout,
                       success_exit_codes=_as_list(ok_codes))
    if not r.succeeded:
        why = 'timed out' if r.timed_out else f'exit code {r.exit_code}'
        tail = r.stderr.strip().splitlines()[-1:] if r.stderr.strip() else []
        raise TINAError(why + (f': {tail[0]}' if tail else ''))
    return {'exit_code': r.exit_code, 'stdout': r.stdout, 'stderr': r.stderr}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='tina', description='TINA — There Is No App. Bash front door to tina.py.')
    sub = p.add_subparsers(dest='command', required=True)

    sub.add_parser('info', help='version, paths, exported functions (JSON)')

    r = sub.add_parser('run', help='run one CLI tool with capture/timeout/retry/logging',
                       description='Runs CMD via invoke_process. By default replays the '
                       "child's captured stdout/stderr (as UTF-8 text, after it exits) and "
                       'exits 0 if its exit code is in --ok-codes, else with that code (124 on '
                       'timeout, 127 if the executable is missing, 128+N if killed by signal '
                       'N). --json prints the result object instead.')
    r.add_argument('--timeout', type=float, default=300)
    r.add_argument('--retry', type=int, default=0)
    r.add_argument('--retry-delay', type=float, default=2)
    r.add_argument('--ok-codes', default='0', help='comma-separated success exit codes')
    r.add_argument('--cwd')
    r.add_argument('--json', action='store_true')
    r.add_argument('cmd', nargs=argparse.REMAINDER, help='-- EXECUTABLE [ARGS...]')

    pl = sub.add_parser('pipeline', help='run ordered steps from a JSON spec, fail-soft',
                        description='SPEC is a JSON list (or {"steps": [...]}) of objects: '
                        'name, cmd (argv list or shell string), and optional critical, skip, '
                        'retry_count, retry_delay_seconds, timeout_seconds, '
                        'success_exit_codes. "-" reads stdin. Exit 0 if no step failed.')
    pl.add_argument('spec')
    pl.add_argument('--name', default='pipeline')
    pl.add_argument('--json', action='store_true')

    pa = sub.add_parser('parallel', help='run commands concurrently from a JSON spec',
                        description='SPEC is a JSON list (or {"jobs": [...]}) of objects: '
                        'name, cmd, optional timeout_seconds, success_exit_codes. '
                        'Exit 0 if every job succeeded.')
    pa.add_argument('spec')
    pa.add_argument('--timeout', type=float, default=600, help='total deadline, seconds')
    pa.add_argument('--json', action='store_true')

    lg = sub.add_parser('log', help='print log events as JSON lines')
    lg.add_argument('--date', help='UTC date YYYY-MM-DD (default today)')
    lg.add_argument('--function')
    lg.add_argument('--status', choices=STATUSES)
    lg.add_argument('--last', type=int)

    sc = sub.add_parser('scaffold', help='relay 1->2: scaffold a script into relay/staging/')
    sc.add_argument('skill_name')
    sc.add_argument('script_path')
    sc.add_argument('description')
    sc.add_argument('--relay-root')

    rg = sub.add_parser('register', help='relay 2->3: record provenance (needs eval evidence)')
    rg.add_argument('function_name')
    rg.add_argument('skill_path')
    rg.add_argument('eval_evidence_path')
    rg.add_argument('--notes', default='')

    sub.add_parser('provenance', help='list baked-function provenance records (JSON)')

    g = sub.add_parser('guidance', help="refresh TINA's block in ~/.claude/CLAUDE.md")
    g.add_argument('--path', help='target file (default ~/.claude/CLAUDE.md)')
    g.add_argument('--preview', action='store_true', help='print the block, write nothing')

    ad = sub.add_parser('adhoc', help='stage 0: keep, find and reuse ad hoc scripts',
                        description='The ad hoc script store (~/.tina, or $TINA_HOME). Find '
                        'before you write; run scratch scripts through it so they are kept '
                        'and their reuse is counted.')
    asub = ad.add_subparsers(dest='adhoc_command', required=True)
    ar = asub.add_parser('run', help='run a script (path or stored hash) and keep it',
                         description='Runs SCRIPT through invoke_process and records the run. '
                         'SCRIPT is a file path (saved, then the original is run; --intent '
                         'required) or a stored hash/prefix (the stored copy is run). Script '
                         'arguments go after "--". Exit codes as for `tina run`.')
    ar.add_argument('script')
    ar.add_argument('--intent', help='one line: what this script/run is for')
    ar.add_argument('--keywords', help='comma-separated, 3-6 words a later search would use')
    ar.add_argument('--interpreter', help='e.g. python3, "uv run" (default: shebang/extension)')
    ar.add_argument('--timeout', type=float, default=300)
    ar.add_argument('--ok-codes', default='0', help='comma-separated success exit codes')
    ar.add_argument('--cwd')
    ar.add_argument('--json', action='store_true')
    asv = asub.add_parser('save', help='keep a script without running it')
    asv.add_argument('script')
    asv.add_argument('--intent', required=True)
    asv.add_argument('--keywords')
    asv.add_argument('--json', action='store_true')
    af = asub.add_parser('find', help='search TINA functions, skills, then stored scripts')
    af.add_argument('query', nargs='+')
    af.add_argument('--limit', type=int, default=10)
    af.add_argument('--json', action='store_true')
    ash = asub.add_parser('show', help='one stored script: record, uses and code')
    ash.add_argument('ref', help='hash or unique 6+ character prefix')
    ash.add_argument('--json', action='store_true')
    ac = asub.add_parser('candidates', help='scripts reused enough to offer the relay')
    ac.add_argument('--min-sessions', type=int, default=2)
    ac.add_argument('--min-uses', type=int, default=3)
    ac.add_argument('--json', action='store_true')
    asu = asub.add_parser('supersede', help='mark a stored script as replaced (or --clear)')
    asu.add_argument('ref', help='hash or unique 6+ character prefix')
    asu.add_argument('by', nargs='?', help="what replaces it: tina.<fn>, skill:<name>, or a hash")
    asu.add_argument('--clear', action='store_true')
    return p


def _exit_code(code: int | None) -> int:
    # A child killed by signal N reports -N; shells report 128+N.
    if code is None:
        return 1
    return 128 - code if code < 0 else code


def _run_exit(r: ProcessResult) -> int:
    """CLI exit code for one run: 0 if it succeeded, 124 on timeout, else the
    child's own code, but never 0 for a failure (exit 0 outside --ok-codes)."""
    if r.timed_out:
        return 124
    if r.succeeded:
        return 0
    return _exit_code(r.exit_code) or 1


def _db_errors() -> tuple:
    try:
        import sqlite3
    except ImportError:   # pragma: no cover
        return ()
    return (sqlite3.Error,)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Exit codes: a run's own code (124 timeout, 127 not
    found, 128+N killed by signal N); pipeline/parallel 0 ok / 1 something
    failed; 2 for usage errors, bad specs and invalid arguments."""
    argv = list(sys.argv[1:] if argv is None else argv)
    script_args: list[str] = []
    if argv[:2] == ['adhoc', 'run'] and '--' in argv:
        # Everything after the first "--" belongs to the script, even if it
        # looks like one of tina's own options.
        i = argv.index('--')
        argv, script_args = argv[:i], argv[i + 1:]
    args = _build_parser().parse_args(argv)
    args.script_args = script_args
    if os.name == 'posix' and threading.current_thread() is threading.main_thread():
        # SIGTERM -> SystemExit, so in-flight children are killed, not orphaned.
        signal.signal(signal.SIGTERM, _raise_exit)
    try:
        return _main(args)
    except (ValueError, OSError, json.JSONDecodeError, TINAError, *_db_errors()) as exc:
        print(f'tina {args.command}: {exc}', file=sys.stderr)
        return 2


def _main(args: argparse.Namespace) -> int:
    c = args.command

    if c == 'info':
        _print_json(get_info())
        return 0

    if c == 'run':
        cmd = list(args.cmd)
        if cmd and cmd[0] == '--':
            cmd = cmd[1:]
        if not cmd:
            print('tina run: missing command (tina run -- EXECUTABLE [ARGS...])', file=sys.stderr)
            return 2
        try:
            r = invoke_process(cmd[0], cmd[1:], working_directory=args.cwd,
                               timeout_seconds=args.timeout, retry_count=args.retry,
                               retry_delay_seconds=args.retry_delay,
                               success_exit_codes=[int(x) for x in args.ok_codes.split(',') if x])
        except TINAError as exc:   # executable not found (fail-fast)
            print(str(exc), file=sys.stderr)
            return 127
        if args.json:
            _print_json(r)
        else:
            sys.stdout.write(r.stdout)
            sys.stderr.write(r.stderr)
        return _run_exit(r)

    if c == 'pipeline':
        steps = []
        for spec in _load_spec(args.spec, 'steps'):
            step = {k: v for k, v in spec.items() if k != 'cmd'}
            if 'cmd' in spec:
                step['file_path'], step['argument_list'] = _cmd_from_spec(spec)
            steps.append(step)
        report = invoke_pipeline(steps, name=args.name)
        if args.json:
            _print_json(report)
        else:
            print(format_pipeline_report(report))
        return 0 if report.succeeded else 1

    if c == 'parallel':
        specs = _load_spec(args.spec, 'jobs')
        names = [s.get('name') for s in specs]
        if not all(isinstance(n, str) and n for n in names) or len(set(names)) != len(names):
            raise ValueError('every job needs a unique, non-empty "name"')
        planned = [(s['name'], *_cmd_from_spec(s),
                    # never outlive the overall deadline
                    min(float(s.get('timeout_seconds', args.timeout)), args.timeout),
                    s.get('success_exit_codes', [0])) for s in specs]
        started = []
        try:
            for name, fp, a, tmo, ok in planned:
                started.append(start_job(name, _cli_job, args=(fp, a, max(1.0, tmo), ok)))
        finally:
            report = wait_jobs(started, timeout_seconds=args.timeout)
        if args.json:
            _print_json(report)
        else:
            mark = {'succeeded': '✔', 'failed': '✖', 'timeout': '⏱'}
            print(f"Parallel {'SUCCEEDED' if report.succeeded else 'FAILED'} in "
                  f'{round(report.duration_ms)}ms: {report.succeeded_count} succeeded, '
                  f'{report.failed_count} failed, {report.timeout_count} timed out')
            for j in report.jobs:
                line = f'  {mark[j.status]} {j.name} [{j.status}] {round(j.duration_ms)}ms'
                print(line + (f' — {j.error}' if j.error else ''))
        return 0 if report.succeeded else 1

    if c == 'log':
        for e in get_log(date=args.date, function=args.function, status=args.status,
                         last=args.last):
            print(json.dumps(e, ensure_ascii=False))
        return 0

    if c == 'scaffold':
        _print_json(new_skill_scaffold(args.skill_name, args.script_path, args.description,
                                       relay_root=args.relay_root))
        return 0

    if c == 'register':
        _print_json(register_baked_function(args.function_name, args.skill_path,
                                            args.eval_evidence_path, notes=args.notes))
        return 0

    if c == 'provenance':
        _print_json(get_provenance())
        return 0

    if c == 'guidance':
        r = update_user_guidance(path=args.path, preview=args.preview)
        if args.preview:
            print(r.block)
        else:
            _print_json({k: v for k, v in asdict(r).items() if k != 'block'})
        return 0

    if c == 'adhoc':
        return _main_adhoc(args)

    return 2  # pragma: no cover


def _short(h: str | None) -> str:
    return (h or '')[:12]


def _print_similar(similar: list[dict]) -> None:
    for s in similar:
        print(f"tina adhoc: similar stored script {_short(s['hash'])} "
              f"[{', '.join(s['keywords'])}]: {s['intent']}", file=sys.stderr)


def _main_adhoc(args: argparse.Namespace) -> int:
    a = args.adhoc_command

    if a == 'run':
        try:
            r = invoke_adhoc_script(
                args.script, args.intent, args.script_args, keywords=args.keywords,
                interpreter=args.interpreter, working_directory=args.cwd,
                timeout_seconds=args.timeout,
                success_exit_codes=[int(x) for x in args.ok_codes.split(',') if x])
        except TINAError as exc:
            print(f'tina adhoc run: {exc}', file=sys.stderr)
            return 127 if 'not found on PATH' in str(exc) else 2
        if args.json:
            _print_json(r)
        else:
            sys.stdout.write(r.process.stdout)
            sys.stderr.write(r.process.stderr)
            if r.script is not None:
                state = 'new' if r.script.is_new else 'already stored'
                if r.script.superseded_by:
                    state += f', superseded by {r.script.superseded_by}'
                print(f'tina adhoc: kept as {_short(r.hash)} ({state}) '
                      f"[{', '.join(r.script.keywords)}]", file=sys.stderr)
                _print_similar(r.script.similar)
            for w in r.warnings:
                print(f'tina adhoc: warning: {w}', file=sys.stderr)
            if r.capture_error:
                print(f'tina adhoc: {r.capture_error}', file=sys.stderr)
        return _run_exit(r.process)

    if a == 'save':
        s = save_adhoc_script(args.script, args.intent, keywords=args.keywords)
        if args.json:
            _print_json(s)
        else:
            print(f"{s.hash}  {'new' if s.is_new else 'already stored'}  "
                  f"[{', '.join(s.keywords)}]  masked={s.masked}\n    {s.path}")
            _print_similar(s.similar)
        return 0

    if a == 'find':
        matches = find_adhoc_scripts(' '.join(args.query), limit=args.limit)
        if args.json:
            _print_json(matches)
        else:
            if not matches:
                print('no stored script matches', file=sys.stderr)
            for m in matches:
                if m.kind != 'script':
                    print(f'{m.kind:<12}{m.path}  hits={m.keyword_hits}  (consider)\n'
                          f'    {m.intent}')
                    continue
                gone = f'  SUPERSEDED by {m.superseded_by}' if m.superseded_by else ''
                print(f'{_short(m.hash)}  {m.language}  hits={m.keyword_hits} uses={m.uses} '
                      f"sessions={m.sessions}  [{', '.join(m.keywords)}]{gone}\n"
                      f'    {m.intent}\n    {m.path}')
        return 0

    if a == 'show':
        info = get_adhoc_script(args.ref)
        if args.json:
            _print_json(info)
        else:
            gone = f"  SUPERSEDED by {info['superseded_by']}" if info['superseded_by'] else ''
            print(f"{info['hash']}  {info['language']}  masked={info['masked']}{gone}\n"
                  f"intent:   {info['intent']}\n"
                  f"keywords: {', '.join(info['keywords'])}\n"
                  f"path:     {info['path']}\n"
                  f"uses:")
            for r in info['runs']:
                outcome = '' if r['kind'] == 'save' else \
                    (' ok' if r['succeeded'] else f" exit={r['exit_code']}")
                print(f"  {r['at']}  {r['kind']}{outcome}  {r['intent'] or ''}")
            print('--- code ---')
            sys.stdout.write(info['code'])
        return 0

    if a == 'candidates':
        cands = get_adhoc_candidates(args.min_sessions, args.min_uses)
        if args.json:
            _print_json(cands)
        else:
            if not cands:
                print('no candidates yet', file=sys.stderr)
            for c in cands:
                print(f"{_short(c['hash'])}  {c['reason']}  [{', '.join(c['keywords'])}]\n"
                      f"    {c['intent']}\n    {c['path']}")
        return 0

    if a == 'supersede':
        if not args.clear and not args.by:
            raise ValueError('say what replaces it (tina.<fn>, skill:<name>, a hash) or --clear')
        _print_json(set_adhoc_superseded(args.ref, None if args.clear else args.by))
        return 0

    return 2  # pragma: no cover


if __name__ == '__main__':
    sys.exit(main())
