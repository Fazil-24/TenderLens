"""Local metrics recorder (spec §10) backed by the ``metrics`` table."""

from __future__ import annotations

from sqlmodel import Session

from tenderlens.store.db import MetricRow


def record_metric(
    session: Session,
    run_id: str,
    tender_id: str,
    name: str,
    value: float,
    **labels: object,
) -> None:
    session.add(
        MetricRow(run_id=run_id, tender_id=tender_id, name=name, value=value, labels=labels)
    )
