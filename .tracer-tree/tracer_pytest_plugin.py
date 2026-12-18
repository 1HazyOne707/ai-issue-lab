"""INTEGRATION_STATUS: OPT_IN_PYTEST_RUNTIME_CAPTURE.
Pytest plugin for test-scoped Tracer Tree runtime observations.

Load explicitly with: python -m pytest -p tracer_pytest_plugin
Runtime events are tagged with the pytest node ID and contain no argument or
return previews by default. This plugin is opt-in and does not alter pytest
behavior or test outcomes.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import tracer


def pytest_configure(config):
    os.environ["TRACER_DISABLE_SUBPROCESS_INJECTION"] = "1"
    log_dir = os.environ.get("TRACER_TREE_LOG_DIR", "tracer_logs")
    project = os.environ.get("TRACER_TREE_PROJECT", Path.cwd().name or "pytest")
    if tracer._LOG_HANDLE is None:
        tracer.start(
            project_name=project,
            log_dir=log_dir,
            capture_previews=False,
            include_pid=True,
        )
    else:
        tracer.set_capture_previews(False)
    tracer.record_ci_run_context()


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    nodeid = item.nodeid
    item_reports = []
    item._tracer_tree_reports = item_reports
    tracer.set_test_context(nodeid)
    try:
        yield
    finally:
        outcome = "incomplete"
        if any(report["outcome"] == "failed" for report in item_reports):
            outcome = "failed"
        elif any(report["outcome"] == "skipped" for report in item_reports):
            outcome = "skipped"
        elif item_reports and all(report["outcome"] == "passed" for report in item_reports):
            outcome = "passed"
        tracer.clear_test_context(outcome, item_reports)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    result = yield
    report = result.get_result()
    reports = getattr(item, "_tracer_tree_reports", None)
    if reports is None:
        reports = []
        item._tracer_tree_reports = reports
    reports.append({"phase": report.when, "outcome": report.outcome})


def pytest_unconfigure(config):
    tracer.stop()
