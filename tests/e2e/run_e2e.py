# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp==1.30.0",
#     "comtypes==1.5.0",
# ]
# [tool.uv]
# exclude-newer = "2026-11-15T00:00:00Z"
# ///
"""Unified opaque-box E2E test runner for adobe-mcp."""
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
from dataclasses import dataclass
import importlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
import unittest

E2E_DIR = Path(__file__).resolve().parent
ROOT = E2E_DIR.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MODULE_ALIASES: dict[str, tuple[str, ...]] = {
    "core": ("e2e_core",),
    "scripts": ("e2e_scripts",),
    "photoshop_com": ("e2e_ps_com_r1", "e2e_ps_com_r2"),
    "photoshop_uxp": ("e2e_ps_uxp",),
    "aftereffects": ("e2e_ae",),
    "premiere": ("e2e_premiere",),
    "scenarios": ("e2e_scenarios",),
    "ps_live": ("e2e_ps_live",),
    "photoshop_live": ("e2e_ps_live",),
}
LIVE_ONLY_STEMS = frozenset({"e2e_ps_live"})
_TIER_CLASS_RE = re.compile(r"^TestTier([1-4])_")
_TIER_METHOD_RE = re.compile(r"^test_tier([1-4])_")
_FIXTURE_ID_RE = re.compile(r"^(setUpModule|setUpClass|tearDownModule|tearDownClass) \((.+)\)$")
_VALID_STATUSES = frozenset({"pass", "fail", "error", "skip"})
_OUTCOME_SEVERITY: dict[str, int] = {"pass": 0, "skip": 1, "fail": 2, "error": 3}


class BaselineError(ValueError):
    """Raised when a baseline path or JSON payload fails validation or I/O."""


class _E2ETestResult(unittest.TextTestResult):
    """TextTestResult collecting per-test status, timing, and fixture errors."""

    def __init__(self, stream: Any, descriptions: bool, verbosity: int, **kwargs: Any) -> None:
        super().__init__(stream, descriptions, verbosity, **kwargs)
        self._started_at: dict[str, float] = {}
        self.test_outcomes: dict[str, str] = {}
        self.test_durations: dict[str, float] = {}
        self.fixture_errors: list[dict[str, Any]] = []
        self.unexpected_success_ids: list[str] = []

    def _record_outcome(self, test_id: str, status: str) -> None:
        prev = self.test_outcomes.get(test_id)
        if prev is None or _OUTCOME_SEVERITY[status] >= _OUTCOME_SEVERITY[prev]:
            self.test_outcomes[test_id] = status

    @staticmethod
    def _canonical_test_id(test: Any) -> str:
        parent = getattr(test, "test_case", None)
        if parent is not None and isinstance(parent, unittest.TestCase):
            return parent.id()
        return test.id()

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._started_at[test.id()] = time.monotonic()

    def stopTest(self, test: unittest.TestCase) -> None:
        started = self._started_at.pop(test.id(), None)
        elapsed = max(0.0, time.monotonic() - started) if started is not None else 0.0
        self.test_durations[test.id()] = round(elapsed, 6)
        super().stopTest(test)

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._record_outcome(test.id(), "pass")

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addFailure(test, err)
        self._record_outcome(test.id(), "fail")

    def addError(self, test: Any, err: Any) -> None:
        super().addError(test, err)
        if isinstance(test, unittest.TestCase):
            self._record_outcome(self._canonical_test_id(test), "error")
        else:
            self.fixture_errors.append({"id": test.id(), "status": "error", "elapsed_seconds": 0.0})

    def addSkip(self, test: Any, reason: str) -> None:
        super().addSkip(test, reason)
        if isinstance(test, unittest.TestCase):
            self._record_outcome(self._canonical_test_id(test), "skip")
        else:
            self.fixture_errors.append({"id": test.id(), "status": "skip", "elapsed_seconds": 0.0})

    def addExpectedFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addExpectedFailure(test, err)
        self._record_outcome(test.id(), "pass")

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._record_outcome(test.id(), "fail")
        self.unexpected_success_ids.append(test.id())

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err: Any) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            exc_type = err[0]
            if issubclass(exc_type, unittest.SkipTest):
                status = "skip"
            elif issubclass(exc_type, test.failureException):
                status = "fail"
            else:
                status = "error"
            self._record_outcome(test.id(), status)


@dataclass(frozen=True)
class DiscoveredTest:
    test: unittest.TestCase
    test_id: str
    module_stem: str
    tier: int
    features: tuple[str, ...]


def _normalize_features(raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,) if raw.strip() else ()
    return tuple(str(item) for item in raw if str(item).strip())


def _extract_metadata(test: unittest.TestCase) -> tuple[int, tuple[str, ...]]:
    method_name = getattr(test, "_testMethodName", "")
    method = getattr(type(test), method_name, None)
    tier = getattr(method, "TIER", getattr(method, "tier", None))
    if tier is None:
        tier = getattr(type(test), "TIER", getattr(type(test), "tier", None))
    if tier is None:
        m = _TIER_METHOD_RE.match(method_name) or _TIER_CLASS_RE.match(type(test).__name__)
        if m:
            tier = int(m.group(1))
    if not isinstance(tier, int) or isinstance(tier, bool) or tier not in (1, 2, 3, 4):
        raise ValueError(f"Test {test.id()} has missing or invalid TIER ({tier!r})")

    raw_features = getattr(method, "FEATURES", getattr(method, "FEATURE", getattr(method, "features", None)))
    if raw_features is None:
        raw_features = getattr(type(test), "FEATURES", getattr(type(test), "FEATURE", getattr(type(test), "features", None)))
    features = _normalize_features(raw_features)
    if not features:
        raise ValueError(f"Test {test.id()} is missing FEATURES metadata")
    return tier, features


def _iter_tests(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_tests(item)
        else:
            yield item


def _resolve_requested_stems(requested: list[str] | None, available_stems: set[str], *, live_ps: bool) -> tuple[list[str] | None, list[str]]:
    if not requested:
        return None, []
    selected: list[str] = []
    errors: list[str] = []
    for raw in requested:
        key = raw.strip()
        low = key.lower()
        if low.endswith(".py"):
            low = low[:-3]
            key = key[:-3]
        candidates: list[str]
        if low in MODULE_ALIASES:
            candidates = list(MODULE_ALIASES[low])
        elif key in available_stems or low in available_stems:
            candidates = [low if low in available_stems else key]
        elif f"e2e_{low}" in available_stems:
            candidates = [f"e2e_{low}"]
        else:
            errors.append(f"Unknown --module {raw!r}; no matching e2e_*.py module found.")
            continue

        if any(c in LIVE_ONLY_STEMS for c in candidates) and not live_ps:
            errors.append(f"Module {raw!r} requires --live-ps to prevent accidental live Photoshop COM invocation.")
            continue
        matched = [c for c in candidates if c in available_stems]
        if not matched:
            errors.append(f"Requested --module {raw!r} resolved to {candidates}, but file(s) do not exist yet.")
            continue
        for m in matched:
            if m not in selected:
                selected.append(m)
    return selected, errors


_STATUS_METRIC_KEY: dict[str, str] = {
    "pass": "passed",
    "fail": "failed",
    "error": "errors",
    "skip": "skipped",
}


def build_run_summary(
    discovered: list[DiscoveredTest],
    result: unittest.TestResult,
    elapsed: float,
    tier_counts: Counter[int],
    feature_counts: Counter[str],
) -> dict[str, Any]:
    """Build the JSON-serializable run summary including per-test and per-tier metrics."""
    outcomes: dict[str, str] = getattr(result, "test_outcomes", {})
    durations: dict[str, float] = getattr(result, "test_durations", {})
    fixture_errors: list[dict[str, Any]] = list(getattr(result, "fixture_errors", []))
    unexpected_success_ids: list[str] = list(getattr(result, "unexpected_success_ids", []))

    skipped_classes: set[str] = set()
    errored_classes: set[str] = set()
    skipped_modules: set[str] = set()
    errored_modules: set[str] = set()
    for entry in fixture_errors:
        m = _FIXTURE_ID_RE.match(str(entry.get("id", "")))
        if not m:
            continue
        phase, target = m.group(1), m.group(2)
        fstatus = entry.get("status")
        if phase == "setUpClass":
            if fstatus == "skip":
                skipped_classes.add(target)
            elif fstatus == "error":
                errored_classes.add(target)
        elif phase == "setUpModule":
            if fstatus == "skip":
                skipped_modules.add(target)
            elif fstatus == "error":
                errored_modules.add(target)

    tier_metrics: dict[str, dict[str, int | float]] = {
        str(t): {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.0}
        for t in (1, 2, 3, 4)
    }
    test_records: list[dict[str, Any]] = []
    for item in discovered:
        if item.test_id in outcomes:
            status = outcomes[item.test_id]
            test_elapsed = float(durations.get(item.test_id, 0.0))
        else:
            class_name = item.test_id.rsplit(".", 1)[0] if "." in item.test_id else ""
            module_candidates = [f"tests.e2e.{item.module_stem}"]
            if item.test_id.count(".") >= 2:
                module_candidates.append(item.test_id.rsplit(".", 2)[0])
            class_errored = class_name in errored_classes
            class_skipped = class_name in skipped_classes and not class_errored
            module_skipped = any(mod in skipped_modules for mod in module_candidates) and not any(
                mod in errored_modules for mod in module_candidates
            )
            status = "skip" if (class_skipped or (module_skipped and not class_errored)) else "error"
            test_elapsed = 0.0

        test_records.append(
            {
                "id": item.test_id,
                "module": item.module_stem,
                "tier": item.tier,
                "features": list(item.features),
                "status": status,
                "elapsed_seconds": test_elapsed,
            }
        )
        tm = tier_metrics[str(item.tier)]
        tm["total"] = int(tm["total"]) + 1
        metric_key = _STATUS_METRIC_KEY[status]
        tm[metric_key] = int(tm[metric_key]) + 1
        tm["elapsed_seconds"] = round(float(tm["elapsed_seconds"]) + test_elapsed, 6)

    passed = (
        result.wasSuccessful()
        and result.testsRun > 0
        and len(result.skipped) == 0
        and not unexpected_success_ids
    )
    return {
        "ok": passed,
        "mode": "run",
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "elapsed_seconds": elapsed,
        "tiers": {str(t): tier_counts.get(t, 0) for t in (1, 2, 3, 4)},
        "features": dict(sorted(feature_counts.items())),
        "failed_ids": [t.id() for t, _ in result.failures],
        "error_ids": [t.id() for t, _ in result.errors],
        "skipped_ids": [t.id() for t, _ in result.skipped],
        "tier_metrics": tier_metrics,
        "tests": test_records,
        "fixture_errors": fixture_errors,
        "unexpected_success_ids": unexpected_success_ids,
    }


def _reject_json_constant(value: str) -> Any:
    raise BaselineError(f"Baseline JSON contains non-finite numeric constant: {value}")


def _validate_non_negative_number(value: Any, field_name: str, *, allow_float: bool = True) -> float | int:
    if isinstance(value, bool):
        raise BaselineError(f"Baseline field {field_name} must not be a boolean.")
    if allow_float:
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise BaselineError(f"Baseline field {field_name} must be a finite non-negative number.")
    else:
        if not isinstance(value, int) or value < 0:
            raise BaselineError(f"Baseline field {field_name} must be a non-negative integer.")
    return value


def _validate_save_baseline_path(raw_path: str | Path) -> Path:
    raw_str = str(raw_path)
    if "\x00" in raw_str:
        raise BaselineError("--save-baseline path must not contain NUL bytes.")
    if isinstance(raw_path, str) and not raw_path.strip():
        raise BaselineError("--save-baseline path must not be empty.")
    try:
        target = Path(raw_path)
        if target.exists() and target.is_dir():
            raise BaselineError(f"--save-baseline path points to an existing directory: {target}")
        probe = target.parent
        while True:
            if probe.exists():
                if not probe.is_dir():
                    raise BaselineError(f"--save-baseline parent ancestor is not a directory: {probe}")
                break
            parent = probe.parent
            if parent == probe:
                break
            probe = parent
        if not probe.exists():
            raise BaselineError(f"--save-baseline target drive/root does not exist: {probe}")
    except BaselineError:
        raise
    except (OSError, ValueError) as exc:
        raise BaselineError(f"Invalid --save-baseline path {raw_str!r}: {exc}") from exc
    return target


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh, indent=2, allow_nan=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def load_baseline(raw_path: str | Path) -> dict[str, Any]:
    """Load and strictly validate a baseline JSON file."""
    raw_str = str(raw_path)
    if "\x00" in raw_str:
        raise BaselineError("--compare-baseline path must not contain NUL bytes.")
    if isinstance(raw_path, str) and not raw_path.strip():
        raise BaselineError("--compare-baseline path must not be empty.")
    try:
        path = Path(raw_path)
        if not path.exists():
            raise BaselineError(f"Baseline file does not exist: {path}")
        if path.is_dir():
            raise BaselineError(f"Baseline path is a directory, expected a JSON file: {path}")
        if not path.is_file():
            raise BaselineError(f"Baseline path is not a regular file: {path}")
    except BaselineError:
        raise
    except (OSError, ValueError) as exc:
        raise BaselineError(f"Invalid --compare-baseline path {raw_str!r}: {exc}") from exc
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BaselineError(f"Failed to read baseline file {path}: {exc}") from exc

    try:
        data = json.loads(raw_text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise BaselineError(f"Invalid JSON in baseline file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise BaselineError("Baseline JSON root must be an object.")

    if "elapsed_seconds" in data:
        _validate_non_negative_number(data["elapsed_seconds"], "elapsed_seconds")

    if "tests" not in data or not isinstance(data["tests"], list):
        raise BaselineError("Baseline JSON must contain a 'tests' list.")

    seen_ids: set[str] = set()
    for idx, entry in enumerate(data["tests"]):
        if not isinstance(entry, dict):
            raise BaselineError(f"Baseline tests[{idx}] must be an object.")
        tid = entry.get("id")
        if not isinstance(tid, str) or not tid.strip():
            raise BaselineError(f"Baseline tests[{idx}].id must be a non-empty string.")
        if tid in seen_ids:
            raise BaselineError(f"Duplicate test id in baseline: {tid!r}")
        seen_ids.add(tid)

        status = entry.get("status")
        if not isinstance(status, str) or status not in _VALID_STATUSES:
            raise BaselineError(f"Baseline tests[{idx}].status must be one of {sorted(_VALID_STATUSES)}.")

        if "elapsed_seconds" in entry:
            _validate_non_negative_number(entry["elapsed_seconds"], f"tests[{idx}].elapsed_seconds")

        if "tier" in entry and entry["tier"] is not None:
            tier_val = entry["tier"]
            if isinstance(tier_val, bool) or not isinstance(tier_val, int) or tier_val not in (1, 2, 3, 4):
                raise BaselineError(f"Baseline tests[{idx}].tier must be an integer in 1..4.")

    if "tier_metrics" in data:
        tm = data["tier_metrics"]
        if not isinstance(tm, dict):
            raise BaselineError("Baseline 'tier_metrics' must be an object.")
        for tier_key, tier_val in tm.items():
            if not isinstance(tier_key, str) or not isinstance(tier_val, dict):
                raise BaselineError(f"Baseline tier_metrics[{tier_key!r}] must be an object.")
            if "elapsed_seconds" in tier_val:
                _validate_non_negative_number(
                    tier_val["elapsed_seconds"], f"tier_metrics[{tier_key!r}].elapsed_seconds"
                )
            for count_field in ("total", "passed", "failed", "errors", "skipped"):
                if count_field in tier_val:
                    _validate_non_negative_number(
                        tier_val[count_field],
                        f"tier_metrics[{tier_key!r}].{count_field}",
                        allow_float=False,
                    )

    return data


def compute_baseline_diff(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare current run summary against a validated baseline dict."""
    baseline_map = {entry["id"]: entry for entry in baseline["tests"]}
    current_map = {entry["id"]: entry for entry in current["tests"]}

    regressions: list[dict[str, str]] = []
    fixed: list[dict[str, str]] = []
    for tid in sorted(baseline_map.keys() & current_map.keys()):
        base_status = baseline_map[tid]["status"]
        cur_status = current_map[tid]["status"]
        if base_status == "pass" and cur_status in ("fail", "error", "skip"):
            regressions.append({"id": tid, "baseline_status": "pass", "current_status": cur_status})
        elif base_status in ("fail", "error", "skip") and cur_status == "pass":
            fixed.append({"id": tid, "baseline_status": base_status, "current_status": "pass"})

    added = sorted(current_map.keys() - baseline_map.keys())
    removed = sorted(baseline_map.keys() - current_map.keys())

    base_elapsed = float(baseline["elapsed_seconds"]) if "elapsed_seconds" in baseline else None
    cur_elapsed = float(current["elapsed_seconds"])
    elapsed_delta = round(cur_elapsed - base_elapsed, 6) if base_elapsed is not None else None

    has_tier_metrics = "tier_metrics" in baseline
    baseline_tests = baseline["tests"]
    has_any_test_tier = any("tier" in entry and entry["tier"] is not None for entry in baseline_tests)

    tier_deltas: dict[str, dict[str, int | float | None]] = {}
    for tier_key in ("1", "2", "3", "4"):
        cur_tier = current["tier_metrics"][tier_key]
        cur_tier_elapsed = float(cur_tier["elapsed_seconds"])
        cur_tier_total = int(cur_tier["total"])

        if has_tier_metrics:
            tm = baseline["tier_metrics"]
            if tier_key in tm:
                b_entry = tm[tier_key]
                b_tier_elapsed = float(b_entry["elapsed_seconds"]) if "elapsed_seconds" in b_entry else None
                b_tier_total = int(b_entry["total"]) if "total" in b_entry else None
            else:
                b_tier_elapsed = 0.0
                b_tier_total = 0
        elif not baseline_tests or has_any_test_tier:
            tier_int = int(tier_key)
            matching = [entry for entry in baseline_tests if entry.get("tier") == tier_int]
            b_tier_total = len(matching)
            if b_tier_total == 0:
                b_tier_elapsed = 0.0
            elif all("elapsed_seconds" in entry for entry in matching):
                b_tier_elapsed = round(sum(float(entry["elapsed_seconds"]) for entry in matching), 6)
            else:
                b_tier_elapsed = None
        else:
            b_tier_total = None
            b_tier_elapsed = None

        delta_seconds = round(cur_tier_elapsed - b_tier_elapsed, 6) if b_tier_elapsed is not None else None
        tier_deltas[tier_key] = {
            "baseline_elapsed_seconds": b_tier_elapsed,
            "current_elapsed_seconds": cur_tier_elapsed,
            "delta_seconds": delta_seconds,
            "baseline_total": b_tier_total,
            "current_total": cur_tier_total,
        }

    return {
        "regressions": regressions,
        "fixed": fixed,
        "added": added,
        "removed": removed,
        "has_regressions": bool(regressions),
        "baseline_elapsed_seconds": base_elapsed,
        "current_elapsed_seconds": cur_elapsed,
        "elapsed_delta_seconds": elapsed_delta,
        "tier_deltas": tier_deltas,
    }


def _format_baseline_diff(diff: dict[str, Any]) -> str:
    delta = diff["elapsed_delta_seconds"]
    delta_str = f"{delta:+.6f}s" if delta is not None else "n/a"
    lines = [
        "Baseline diff: "
        f"regressions={len(diff['regressions'])} "
        f"fixed={len(diff['fixed'])} "
        f"added={len(diff['added'])} "
        f"removed={len(diff['removed'])} "
        f"elapsed_delta={delta_str}"
    ]
    for label, key in (("Regressions", "regressions"), ("Fixed", "fixed")):
        items = diff[key]
        if items:
            lines.append(f"  {label}:")
            for entry in items[:20]:
                lines.append(f"    - {entry['id']}: {entry['baseline_status']} -> {entry['current_status']}")
            if len(items) > 20:
                lines.append(f"    ... and {len(items) - 20} more")
    for label, key in (("Added", "added"), ("Removed", "removed")):
        items = diff[key]
        if items:
            lines.append(f"  {label}:")
            for tid in items[:20]:
                lines.append(f"    - {tid}")
            if len(items) > 20:
                lines.append(f"    ... and {len(items) - 20} more")
    return "\n".join(lines)


def _emit_baseline_error(message: str, *, mode: str, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "mode": mode, "baseline_error": message}, indent=2))
    else:
        print(f"ERROR: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tier", type=int, choices=(1, 2, 3, 4), action="append", help="Filter tests by tier (repeatable)")
    parser.add_argument("--module", action="append", help="Filter by module alias or stem (e.g. core, scripts, photoshop_com)")
    parser.add_argument("--live-ps", action="store_true", help="Include live Photoshop 2027 COM suite (e2e_ps_live.py)")
    parser.add_argument("--list", action="store_true", help="List discovered tests and counts without running")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON summary to stdout")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose unittest output")
    parser.add_argument("--save-baseline", type=str, default=None, metavar="PATH", help="Save run metrics baseline JSON atomically to PATH")
    parser.add_argument("--compare-baseline", type=str, default=None, metavar="PATH", help="Compare run metrics against baseline JSON at PATH")
    options = parser.parse_args(argv)

    if not options.json:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                with contextlib.suppress(OSError, ValueError, AttributeError):
                    stream.reconfigure(errors="replace")

    if options.list and (options.save_baseline is not None or options.compare_baseline is not None):
        return _emit_baseline_error(
            "--list cannot be combined with --save-baseline or --compare-baseline.",
            mode="list",
            as_json=options.json,
        )

    save_target: Path | None = None
    if options.save_baseline is not None:
        try:
            save_target = _validate_save_baseline_path(options.save_baseline)
        except BaselineError as exc:
            return _emit_baseline_error(str(exc), mode="run", as_json=options.json)

    loaded_baseline: dict[str, Any] | None = None
    if options.compare_baseline is not None:
        try:
            loaded_baseline = load_baseline(options.compare_baseline)
        except BaselineError as exc:
            return _emit_baseline_error(str(exc), mode="run", as_json=options.json)

    all_files = sorted(E2E_DIR.glob("e2e_*.py"))
    available_stems = {p.stem for p in all_files}
    requested_stems, resolution_errors = _resolve_requested_stems(options.module, available_stems, live_ps=options.live_ps)

    discovery_errors: list[str] = list(resolution_errors)
    discovered: list[DiscoveredTest] = []
    tiers_filter = set(options.tier) if options.tier else {1, 2, 3, 4}

    if not discovery_errors:
        loader = unittest.TestLoader()
        with contextlib.redirect_stdout(sys.stderr) if options.json else contextlib.nullcontext():
            for file_path in all_files:
                stem = file_path.stem
                if stem in LIVE_ONLY_STEMS and not options.live_ps:
                    continue
                if requested_stems is not None and stem not in requested_stems:
                    continue
                mod_name = f"tests.e2e.{stem}"
                try:
                    module = importlib.import_module(mod_name)
                    suite = loader.loadTestsFromModule(module)
                except Exception as exc:  # noqa: BLE001
                    discovery_errors.append(f"Failed importing {mod_name}: {exc}")
                    continue
                for test in _iter_tests(suite):
                    if isinstance(test, unittest.loader._FailedTest):  # type: ignore[attr-defined]
                        discovery_errors.append(f"Load failure in {mod_name}: {test.id()}")
                        continue
                    try:
                        tier, features = _extract_metadata(test)
                    except ValueError as exc:
                        discovery_errors.append(str(exc))
                        continue
                    if tier in tiers_filter:
                        discovered.append(
                            DiscoveredTest(
                                test=test,
                                test_id=test.id(),
                                module_stem=stem,
                                tier=tier,
                                features=features,
                            )
                        )

    if not discovery_errors and not discovered:
        discovery_errors.append("No tests matched the selected filters.")

    tier_counts = Counter(item.tier for item in discovered)
    feature_counts: Counter[str] = Counter()
    for item in discovered:
        for feat in item.features:
            feature_counts[feat] += 1

    if discovery_errors:
        if options.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "mode": "list" if options.list else "run",
                        "discovery_errors": discovery_errors,
                        "total": len(discovered),
                    },
                    indent=2,
                )
            )
        else:
            for err in discovery_errors:
                print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if options.list:
        payload = {
            "ok": True,
            "mode": "list",
            "total": len(discovered),
            "tiers": {str(t): tier_counts.get(t, 0) for t in (1, 2, 3, 4)},
            "features": dict(sorted(feature_counts.items())),
            "tests": [
                {
                    "id": item.test_id,
                    "module": item.module_stem,
                    "tier": item.tier,
                    "features": list(item.features),
                }
                for item in discovered
            ],
        }
        if options.json:
            print(json.dumps(payload, indent=2))
        else:
            for item in discovered:
                print(f"[T{item.tier}] [{','.join(item.features)}] {item.test_id}")
            print(f"\nTotal: {len(discovered)} tests")
            print("Tiers:", ", ".join(f"T{t}={tier_counts.get(t, 0)}" for t in (1, 2, 3, 4)))
            print("Features:", ", ".join(f"{k}={v}" for k, v in sorted(feature_counts.items())))
        return 0

    run_suite = unittest.TestSuite([item.test for item in discovered])
    runner_stream = sys.stderr if options.json else sys.stdout
    runner = unittest.TextTestRunner(
        stream=runner_stream,
        verbosity=2 if options.verbose else 1,
        buffer=options.json,
        resultclass=_E2ETestResult,
    )
    started = time.monotonic()
    with contextlib.redirect_stdout(sys.stderr) if options.json else contextlib.nullcontext():
        result = runner.run(run_suite)
    elapsed = round(time.monotonic() - started, 3)

    summary = build_run_summary(discovered, result, elapsed, tier_counts, feature_counts)
    baseline_snapshot = dict(summary)

    if loaded_baseline is not None:
        diff = compute_baseline_diff(loaded_baseline, summary)
        summary["baseline_diff"] = diff
        summary["ok"] = bool(summary["ok"]) and not diff["has_regressions"]

    save_error: str | None = None
    if save_target is not None:
        try:
            _atomic_write_json(save_target, baseline_snapshot)
        except (OSError, TypeError, ValueError) as exc:
            save_error = f"Failed to write baseline {save_target}: {exc}"
            summary["ok"] = False
            summary["baseline_error"] = save_error

    if options.json:
        print(json.dumps(summary, indent=2, allow_nan=False))
    else:
        if len(result.skipped) > 0:
            print(f"ERROR: {len(result.skipped)} test(s) were skipped; silent skipping is forbidden.", file=sys.stderr)
        if save_target is not None:
            if save_error is not None:
                print(f"ERROR: {save_error}", file=sys.stderr)
            else:
                print(f"Saved baseline: {save_target}")
        if "baseline_diff" in summary:
            print(_format_baseline_diff(summary["baseline_diff"]))

    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
