from pathlib import Path

import pytest

from agent_app.semantic.layer import PACKAGE_METRICS
from agent_app.semantic.loader import load_metrics
from agent_app.semantic.models import Metric, Provenance


def test_four_yaml_load() -> None:
    metrics = load_metrics(PACKAGE_METRICS)
    ids = {item.id for item in metrics}
    assert ids == {
        "revenue.gmv",
        "revenue.signed",
        "revenue.confirmed",
        "revenue.cash",
    }
    for item in metrics:
        assert item.status == "certified"
        assert item.provenance.confirmed_by


def test_duplicate_id_fails(tmp_path: Path) -> None:
    sample = (PACKAGE_METRICS / "revenue.gmv.yaml").read_text(encoding="utf-8")
    (tmp_path / "a.yaml").write_text(sample, encoding="utf-8")
    (tmp_path / "b.yaml").write_text(sample, encoding="utf-8")
    with pytest.raises(ValueError, match="重复指标"):
        load_metrics(tmp_path)


def test_certified_missing_confirmed_by() -> None:
    from agent_app.semantic.loader import _validate

    metric = Metric(
        id="revenue.x",
        name="x",
        definition="xx",
        status="certified",
        owner="finance",
        order_scope="signed",
        time_field="signed_at",
        refund_policy="deduct",
        sql="select 1 as value from t where tenant_id = %(tenant_id)s and store_id = %(store_id)s",
        provenance=Provenance(confirmed_by=None),
    )
    with pytest.raises(ValueError, match="confirmed_by"):
        _validate(metric, source="x.yaml")


def test_sql_must_be_select() -> None:
    from agent_app.semantic.loader import _validate

    metric = Metric(
        id="revenue.x",
        name="x",
        definition="xx",
        status="draft",
        owner="finance",
        order_scope="signed",
        time_field="signed_at",
        refund_policy="deduct",
        sql="delete from t where tenant_id = %(tenant_id)s and store_id = %(store_id)s",
        provenance=Provenance(),
    )
    with pytest.raises(ValueError, match="SELECT"):
        _validate(metric, source="x.yaml")
