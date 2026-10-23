from __future__ import annotations

from sqlalchemy import Engine
from sqlmodel import Session, select

from tenderlens.config import Settings
from tenderlens.obs.metrics import record_metric
from tenderlens.obs.tracing import tracing_enabled
from tenderlens.store.db import MetricRow


def test_record_metric_persists_labels(engine: Engine) -> None:
    with Session(engine) as s:
        record_metric(s, "run_1", "tnd_1", "latency_s", 1.5, step="intake")
        s.commit()
        row = s.exec(select(MetricRow)).one()
    assert (row.name, row.value, row.labels) == ("latency_s", 1.5, {"step": "intake"})


def test_tracing_is_off_by_default() -> None:
    assert not tracing_enabled(Settings())
    assert tracing_enabled(Settings(langfuse_enabled=True))
