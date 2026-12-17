from agent_app.api.observability import EXECUTION_DURATION_BUCKETS, ApiMetrics


def test_execution_histogram_includes_300s_bucket() -> None:
    assert 300 in EXECUTION_DURATION_BUCKETS
    text = ApiMetrics().export().decode("utf-8")
    assert "agent_task_execution_duration_seconds_bucket" in text
    assert 'le="300.0"' in text
    assert 'le="10.0"' in text
