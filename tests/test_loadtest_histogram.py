import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "loadtest_api.py"
_SPEC = importlib.util.spec_from_file_location("loadtest_api", _PATH)
assert _SPEC and _SPEC.loader
loadtest_api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(loadtest_api)

METRIC = "agent_task_execution_duration_seconds"


def _text(count_05: int, count_1: int, total: int) -> str:
    return (
        "# TYPE agent_task_execution_duration_seconds histogram\n"
        f'agent_task_execution_duration_seconds_bucket{{le="0.5"}} {count_05}\n'
        f'agent_task_execution_duration_seconds_bucket{{le="1.0"}} {count_1}\n'
        f'agent_task_execution_duration_seconds_bucket{{le="+Inf"}} {total}\n'
        f"agent_task_execution_duration_seconds_count {total}\n"
    )


def test_histogram_p95_interpolates_wide_bucket() -> None:
    snap, err = loadtest_api._require_histogram(_text(0, 38, 38), METRIC)
    assert err == "" and snap is not None
    count, buckets = snap
    value, overflow = loadtest_api._histogram_approx_p95(sorted(buckets.items()), count)
    assert overflow is False
    assert value is not None
    assert abs(value - 0.975) < 1e-9


def test_histogram_delta_drops_history() -> None:
    before_snap, _ = loadtest_api._require_histogram(_text(0, 1, 1), METRIC)
    after_snap, _ = loadtest_api._require_histogram(_text(0, 39, 39), METRIC)
    assert before_snap is not None and after_snap is not None
    before_count, before = before_snap
    after_count, after = after_snap
    delta = loadtest_api._bucket_delta(before, after)
    samples = after_count - before_count
    assert samples == 38
    assert dict(delta)[1.0] == 38
    value, overflow = loadtest_api._histogram_approx_p95(delta, samples)
    assert overflow is False
    assert value is not None
    assert abs(value - 0.975) < 1e-9


def test_histogram_overflow_plus_inf_returns_null() -> None:
    snap, err = loadtest_api._require_histogram(_text(0, 8, 10), METRIC)
    assert err == "" and snap is not None
    count, buckets = snap
    value, overflow = loadtest_api._histogram_approx_p95(sorted(buckets.items()), count)
    assert overflow is True
    assert value is None


def test_fresh_metrics_fails_when_history_exists() -> None:
    assert loadtest_api._fresh_metrics_error(3) is not None
    assert loadtest_api._fresh_metrics_error(0) is None


def test_require_histogram_rejects_empty_or_missing() -> None:
    snap, err = loadtest_api._require_histogram("", METRIC)
    assert snap is None
    assert "空" in err
    snap, err = loadtest_api._require_histogram("# only comments\n", METRIC)
    assert snap is None
    assert err
