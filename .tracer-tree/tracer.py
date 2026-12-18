"""Tracer Tree runtime observer.

INTEGRATION_STATUS: TEST_AWARE_RUNTIME_EVENTS_AVAILABLE.
The opt-in pytest plugin adds test IDs/outcomes to function-call observations.
Pytest mode disables argument/return previews. See README.md for invocation
and evidence limitations; this is not line or branch coverage.
"""
import sys
import os
import json
import time
import builtins
import threading
import subprocess
from contextvars import ContextVar, copy_context
from pathlib import Path
from datetime import datetime
from collections import defaultdict

_PROJECT_NAME = "untitled"
_LOG_FILE = None
_LOG_HANDLE = None
_LOCK = threading.Lock()
_THREAD_STATE = threading.local()
_TEST_CONTEXT = ContextVar("tracer_tree_test_context", default=None)
_ORIGINAL_THREAD_START = None
_CAPTURE_PREVIEWS = True
_CALL_COUNTS = defaultdict(int)
_CALL_DURATIONS = defaultdict(float)
_IMPORTS = set()
_FILES_READ = set()
_FILES_WRITTEN = set()
_FILES_OPENED = defaultdict(int)
_FUNCTIONS_CALLED = set()
_CALL_SEQUENCE = 0

_INSTRUMENTATION_FILES = {os.path.normcase(os.path.abspath(__file__)),
    os.path.normcase(os.path.abspath(os.path.join(os.path.dirname(__file__), "tracer_pytest_plugin.py")))}

_IGNORE_PATHS = ["/usr/", "/usr/local/", "/lib/", "/opt/", "/etc/", "site-packages", "dist-packages", "tracer.py", "__pycache__", ".pyc", "frozen importlib", "frozen zipimport", "zipimport", "pkgutil"]

def _should_trace(filename):
    if filename is None:
        return False
    if os.path.normcase(os.path.abspath(filename)) in _INSTRUMENTATION_FILES:
        return False
    f = filename.lower()
    if f.startswith("<frozen "):
        return False
    for ign in _IGNORE_PATHS:
        if ign in f:
            return False
    return True

def _call_stack():
    stack = getattr(_THREAD_STATE, "call_stack", None)
    if stack is None:
        stack = []
        _THREAD_STATE.call_stack = stack
    return stack


def _current_test_id():
    context = _TEST_CONTEXT.get()
    return context["nodeid"] if context is not None and context["active"] else None


def _install_test_thread_context():
    """Inherit the originating test at Thread.start, never the later active test."""
    global _ORIGINAL_THREAD_START
    if _ORIGINAL_THREAD_START is not None:
        return
    original_start = threading.Thread.start
    _ORIGINAL_THREAD_START = original_start

    def start_with_context(thread, *args, **kwargs):
        if _current_test_id() is None:
            return original_start(thread, *args, **kwargs)
        context = copy_context()
        original_run = thread.run

        def run_with_context():
            try:
                return context.run(original_run)
            finally:
                thread.run = original_run

        thread.run = run_with_context
        try:
            return original_start(thread, *args, **kwargs)
        except BaseException:
            thread.run = original_run
            raise

    threading.Thread.start = start_with_context


def _restore_test_thread_context():
    global _ORIGINAL_THREAD_START
    if _ORIGINAL_THREAD_START is not None:
        threading.Thread.start = _ORIGINAL_THREAD_START
        _ORIGINAL_THREAD_START = None


def _current_caller():
    stack = _call_stack()
    if stack:
        return stack[-1]["function"]
    return "<module>"


def set_capture_previews(enabled):
    """Enable or disable argument/return previews for the active capture."""
    global _CAPTURE_PREVIEWS
    _CAPTURE_PREVIEWS = bool(enabled)


def record_ci_run_context():
    """Record both the PR head SHA and the exact commit checked out by Actions."""
    repository = os.environ.get("GITHUB_REPOSITORY")
    tested_commit_sha = os.environ.get("GITHUB_SHA")
    run_id = os.environ.get("GITHUB_RUN_ID")
    workspace = os.environ.get("GITHUB_WORKSPACE")
    event_name = os.environ.get("GITHUB_EVENT_NAME")
    event_payload = {}
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if event_path:
        try:
            with _original_open(event_path, "r", encoding="utf-8") as stream:
                event_payload = json.load(stream)
        except (OSError, UnicodeError, json.JSONDecodeError):
            event_payload = {}

    pull_request = event_payload.get("pull_request") if isinstance(event_payload, dict) else None
    if event_name in {"pull_request", "pull_request_target"}:
        head = pull_request.get("head") if isinstance(pull_request, dict) else None
        base = pull_request.get("base") if isinstance(pull_request, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else None
        base_sha = base.get("sha") if isinstance(base, dict) else None
        if not isinstance(head_sha, str) or not head_sha:
            return False
    else:
        head_sha = tested_commit_sha
        base_sha = None

    if not all(isinstance(value, str) and value for value in (
        repository, tested_commit_sha, head_sha, run_id, workspace,
    )):
        return False
    _emit("ci_run_context", {
        "repository": repository,
        "commit_sha": head_sha,
        "head_sha": head_sha,
        "tested_commit_sha": tested_commit_sha,
        "base_sha": base_sha,
        "event": event_name,
        "run_id": run_id,
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "workflow": os.environ.get("GITHUB_WORKFLOW"),
        "job": os.environ.get("GITHUB_JOB"),
        "workspace": workspace,
    })
    return True
def set_test_context(nodeid):
    """Begin an execution context with a lifetime shared by its child tasks."""
    _install_test_thread_context()
    previous = _TEST_CONTEXT.get()
    if previous is not None:
        previous["active"] = False
    context = {"nodeid": str(nodeid), "active": True}
    _TEST_CONTEXT.set(context)
    _emit("pytest_test_start", {"test_id": context["nodeid"]})


def clear_test_context(outcome, reports=None):
    """Close the context so late background work stays unassigned."""
    context = _TEST_CONTEXT.get()
    if context is not None:
        _emit("pytest_test_end", {
            "test_id": context["nodeid"],
            "outcome": str(outcome),
            "reports": reports if isinstance(reports, list) else [],
        })
        context["active"] = False
    _TEST_CONTEXT.set(None)

_original_open = builtins.open

def _patched_open(file, mode="r", *args, **kwargs):
    result = _original_open(file, mode, *args, **kwargs)
    try:
        path = str(Path(file).resolve())
    except Exception:
        path = str(file)
    _FILES_OPENED[path] += 1
    if any(m in str(mode) for m in ("r", "R")):
        _FILES_READ.add(path)
        event = "file_read"
    elif any(m in str(mode) for m in ("w", "a", "x", "+")):
        _FILES_WRITTEN.add(path)
        event = "file_write"
    else:
        event = "file_open"
    if _LOG_HANDLE:
        entry = {
            "schema_version": "1.1",
            "ts": time.time(),
            "dt": datetime.now().isoformat(),
            "type": event,
            "project": _PROJECT_NAME,
            "thread": threading.current_thread().name,
            "payload": {"path": path, "mode": str(mode), "caller": _current_caller(), "test_id": _current_test_id(), "thread_id": threading.get_ident()}
        }
        with _LOCK:
            _LOG_HANDLE.write(json.dumps(entry, default=str) + "\n")
            _LOG_HANDLE.flush()
    return result

_original_import = builtins.__import__

def _patched_import(name, globals=None, locals=None, fromlist=(), level=0):
    result = _original_import(name, globals, locals, fromlist, level)
    top = name.split(".")[0]
    if top not in _IMPORTS:
        _IMPORTS.add(top)
        if _LOG_HANDLE:
            entry = {
                "schema_version": "1.1",
                "ts": time.time(),
                "dt": datetime.now().isoformat(),
                "type": "import",
                "project": _PROJECT_NAME,
                "thread": threading.current_thread().name,
                "payload": {"module": name, "top_level": top, "caller": _current_caller(), "test_id": _current_test_id(), "thread_id": threading.get_ident()}
            }
            with _LOCK:
                _LOG_HANDLE.write(json.dumps(entry, default=str) + "\n")
                _LOG_HANDLE.flush()
    return result

def _tracer(frame, event, arg):
    global _CALL_SEQUENCE

    filename = frame.f_code.co_filename
    if not _should_trace(filename):
        return _tracer

    func_name = frame.f_code.co_name
    lineno = frame.f_lineno
    module_name = frame.f_globals.get("__name__", "<unknown>")
    full_name = f"{module_name}.{func_name}"
    stack = _call_stack()
    thread_id = threading.get_ident()

    if event == "call":
        _FUNCTIONS_CALLED.add(full_name)
        _CALL_COUNTS[full_name] += 1

        _CALL_SEQUENCE += 1
        call_id = _CALL_SEQUENCE
        test_id = _current_test_id()
        parent_call_id = stack[-1]["call_id"] if stack and stack[-1]["test_id"] == test_id else None
        call_info = {
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "function": full_name,
            "file": filename,
            "line": lineno,
            "start": time.time(),
            "test_id": test_id,
        }
        stack.append(call_info)

        if _LOG_HANDLE:
            payload = {
                "call_id": call_id,
                "parent_call_id": parent_call_id,
                "function": full_name,
                "file": filename,
                "line": lineno,
                "depth": len(stack) - 1,
                "test_id": test_id,
                "thread_id": thread_id,
            }
            if _CAPTURE_PREVIEWS:
                local_vars = dict(frame.f_locals)
                argcount = frame.f_code.co_argcount
                varnames = frame.f_code.co_varnames[:argcount]
                parts = []
                for key in varnames:
                    if key in local_vars:
                        try:
                            parts.append(f"{key}={repr(local_vars[key])[:40]}")
                        except Exception:
                            pass
                payload["args_preview"] = ", ".join(parts)[:80]
            entry = {
                "schema_version": "1.1",
                "ts": time.time(),
                "dt": datetime.now().isoformat(),
                "type": "call",
                "project": _PROJECT_NAME,
                "thread": threading.current_thread().name,
                "payload": payload,
            }
            with _LOCK:
                _LOG_HANDLE.write(json.dumps(entry, default=str) + "\n")
                _LOG_HANDLE.flush()

    elif event == "return":
        if stack:
            call_info = stack.pop()
            duration = time.time() - call_info["start"]
            _CALL_DURATIONS[call_info["function"]] += duration

            if _LOG_HANDLE:
                payload = {
                    "call_id": call_info["call_id"],
                    "parent_call_id": call_info["parent_call_id"],
                    "function": call_info["function"],
                    "duration_ms": round(duration * 1000, 3),
                    "depth": len(stack),
                    "test_id": call_info["test_id"],
                    "thread_id": thread_id,
                }
                if _CAPTURE_PREVIEWS:
                    try:
                        payload["return_preview"] = repr(arg)[:60]
                    except Exception:
                        payload["return_preview"] = "<unrepresentable>"
                entry = {
                    "schema_version": "1.1",
                    "ts": time.time(),
                    "dt": datetime.now().isoformat(),
                    "type": "return",
                    "project": _PROJECT_NAME,
                    "thread": threading.current_thread().name,
                    "payload": payload,
                }
                with _LOCK:
                    _LOG_HANDLE.write(json.dumps(entry, default=str) + "\n")
                    _LOG_HANDLE.flush()

    return _tracer

# Subprocess child process tracing
_original_subprocess_run = subprocess.run
_original_subprocess_popen_init = subprocess.Popen.__init__
_cwd = str(Path.cwd())

def _inject(cmd_list):
    if os.environ.get("TRACER_DISABLE_SUBPROCESS_INJECTION") == "1":
        return cmd_list
    if not isinstance(cmd_list, list) or len(cmd_list) < 2:
        return cmd_list
    if cmd_list[1] == "-c" and isinstance(cmd_list[2] if len(cmd_list) > 2 else None, str) and "TRACER_AUTO_START" in (cmd_list[2] if len(cmd_list) > 2 else ""):
        return cmd_list  # already injected, don't double-wrap
    if cmd_list[1] == "-c" and isinstance(cmd_list[2] if len(cmd_list) > 2 else None, str) and "TRACER_AUTO_START" in (cmd_list[2] if len(cmd_list) > 2 else ""):
        return cmd_list  # already injected, don't double-wrap
    exe = cmd_list[0]
    if not (exe.endswith("python") or exe.endswith("python3") or "python" in exe):
        return cmd_list
    bootstrap = (
        f'import sys; sys.path.insert(0, "{_cwd}"); '
        f'import os; os.environ["TRACER_AUTO_START"] = "1"; '
        f'os.environ["TRACER_PROJECT"] = "{_PROJECT_NAME}"; '
        f'import tracer; '
    )
    if len(cmd_list) >= 3 and cmd_list[1] == "-m":
        module = cmd_list[2]
        rest = cmd_list[3:]
        return [exe, "-c", bootstrap + f'import sys; sys.argv = ["-m", "{module}"]; import runpy; runpy.run_module("{module}", run_name="__main__")'] + rest
    script = cmd_list[1]
    script_dir = str(Path(script).parent)
    rest = cmd_list[2:]
    return [exe, "-c", bootstrap + f'import sys; sys.path.insert(0, "{script_dir}"); sys.argv = ["{script}"]; import runpy; runpy.run_path("{script}", run_name="__main__")'] + rest

def _patched_subprocess_run(*args, **kwargs):
    cmd = args[0] if args else []
    if isinstance(cmd, list):
        cmd = _inject(cmd)
    return _original_subprocess_run(cmd, *args[1:], **kwargs)

def _patched_popen_init(self, *args, **kwargs):
    cmd = args[0] if args else []
    if isinstance(cmd, list):
        cmd = _inject(cmd)
    return _original_subprocess_popen_init(self, cmd, *args[1:], **kwargs)

subprocess.run = _patched_subprocess_run
subprocess.Popen.__init__ = _patched_popen_init

def start(project_name="untitled", log_dir="tracer_logs", *, capture_previews=True, include_pid=False):
    global _PROJECT_NAME, _LOG_FILE, _LOG_HANDLE, _CAPTURE_PREVIEWS
    if _LOG_HANDLE is not None:
        return _LOG_FILE
    _PROJECT_NAME = project_name
    _CAPTURE_PREVIEWS = bool(capture_previews)
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_project_name = "".join(
        char if char.isalnum() or char in "._-" else "_"
        for char in str(project_name)
    ).strip("._-") or "untitled"
    process_suffix = f"_{os.getpid()}" if include_pid else ""
    _LOG_FILE = log_path / f"{safe_project_name}_{timestamp}{process_suffix}.jsonl"
    _LOG_HANDLE = open(_LOG_FILE, "w", buffering=1)
    builtins.open = _patched_open
    builtins.__import__ = _patched_import
    sys.settrace(_tracer)
    threading.settrace(_tracer)
    _emit("tracer_start", {
        "schema_version": "1.1",
        "log_file": str(_LOG_FILE),
        "pid": os.getpid(),
        "cwd": str(Path.cwd()),
        "capture_previews": _CAPTURE_PREVIEWS,
    })
    print(f"[TRACER] Started logging to {_LOG_FILE}")
    return _LOG_FILE

def _emit(event_type, payload):
    global _LOG_HANDLE
    if _LOG_HANDLE is None:
        return
    entry = {
        "schema_version": "1.1",
        "ts": time.time(),
        "dt": datetime.now().isoformat(),
        "type": event_type,
        "project": _PROJECT_NAME,
        "thread": threading.current_thread().name,
        "payload": {**payload, "test_id": payload.get("test_id", _current_test_id()), "thread_id": threading.get_ident()},
    }
    with _LOCK:
        _LOG_HANDLE.write(json.dumps(entry, default=str) + "\n")
        _LOG_HANDLE.flush()

def stop():
    global _LOG_HANDLE

    if _LOG_HANDLE is None:
        return

    sys.settrace(None)
    threading.settrace(None)
    _restore_test_thread_context()
    context = _TEST_CONTEXT.get()
    if context is not None:
        context["active"] = False
    _TEST_CONTEXT.set(None)
    builtins.open = _original_open
    builtins.__import__ = _original_import
    written_not_read = _FILES_WRITTEN - _FILES_READ
    read_not_written = _FILES_READ - _FILES_WRITTEN
    if _LOG_HANDLE:
        _LOG_HANDLE.write(json.dumps({"schema_version": "1.1", "type": "summary_calls", "payload": dict(_CALL_COUNTS)}, default=str) + "\n")
        _LOG_HANDLE.write(json.dumps({"schema_version": "1.1", "type": "summary_durations", "payload": {k: round(v * 1000, 3) for k, v in _CALL_DURATIONS.items()}}, default=str) + "\n")
        _LOG_HANDLE.write(json.dumps({"schema_version": "1.1", "type": "summary_files_read", "payload": sorted(_FILES_READ)}, default=str) + "\n")
        _LOG_HANDLE.write(json.dumps({"schema_version": "1.1", "type": "summary_files_written", "payload": sorted(_FILES_WRITTEN)}, default=str) + "\n")
        _LOG_HANDLE.write(json.dumps({"schema_version": "1.1", "type": "anomaly_written_not_read", "payload": sorted(written_not_read)}, default=str) + "\n")
        _LOG_HANDLE.write(json.dumps({"schema_version": "1.1", "type": "anomaly_read_not_written", "payload": sorted(read_not_written)}, default=str) + "\n")
        _LOG_HANDLE.close()
        _LOG_HANDLE = None
    print("\n" + "=" * 60)
    print("TRACER SUMMARY")
    print("=" * 60)
    print(f"Log file: {_LOG_FILE}")
    print(f"Total unique functions called: {len(_FUNCTIONS_CALLED)}")
    print(f"Total function calls: {sum(_CALL_COUNTS.values())}")
    print(f"Unique imports: {len(_IMPORTS)}")
    print(f"Files read: {len(_FILES_READ)}")
    print(f"Files written: {len(_FILES_WRITTEN)}")
    if written_not_read:
        print(f"\n⚠️  FILES WRITTEN BUT NEVER READ ({len(written_not_read)}):")
        for f in sorted(written_not_read)[:10]:
            print(f"   - {f}")
        if len(written_not_read) > 10:
            print(f"   ... and {len(written_not_read) - 10} more")
    if read_not_written:
        print(f"\n📖 FILES READ BUT NEVER WRITTEN ({len(read_not_written)}):")
        for f in sorted(read_not_written)[:10]:
            print(f"   - {f}")
        if len(read_not_written) > 10:
            print(f"   ... and {len(read_not_written) - 10} more")
    sorted_durations = sorted(_CALL_DURATIONS.items(), key=lambda x: x[1], reverse=True)
    if sorted_durations:
        print("\n⏱️  TOP 10 SLOWEST FUNCTIONS (total ms):")
        for name, dur in sorted_durations[:10]:
            calls = _CALL_COUNTS[name]
            avg = (dur / calls * 1000) if calls else 0
            print(f"   {name}: {dur * 1000:.1f}ms total ({calls} calls, {avg:.2f}ms avg)")
    print("=" * 60)

import atexit
atexit.register(stop)

if os.environ.get("TRACER_AUTO_START") == "1" and _LOG_HANDLE is None:
    start(project_name=os.environ.get("TRACER_PROJECT", "trading_system"))
