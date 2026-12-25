"""The alert CSV export: rows on success, 503 when the alert store cannot be read."""
from __future__ import annotations

import asyncio
import sqlite3
import uuid

import pytest
from fastapi import HTTPException

from backend.api.routes.alerts import export_alerts
from backend.models.alert import AlertCreate
from backend.storage.ae_alarms_db import AeAlarmsDB
from backend.storage.repositories import AlertRepository


@pytest.fixture
def repo(tmp_path):
    db = AeAlarmsDB.open(tmp_path / "export.db")
    try:
        yield AlertRepository(alarms_db=db)
    finally:
        db.close()


def _export(repo):
    return asyncio.run(export_alerts(format="csv", alert_repo=repo)).body.decode().splitlines()


def test_export_lists_alerts_and_an_empty_store_gives_only_the_header(repo):
    assert len(_export(repo)) == 1
    repo.create(AlertCreate(rule_id=uuid.uuid4(), rule_name="CPU hot", metric_source="system", metric_name="cpu_temp_c",
                            current_value=91.0, threshold_value=82.0, severity="warning", message="hot", source_host="box"))
    header, row = _export(repo)
    assert header.startswith("alert_id,rule_name") and "CPU hot" in row


def test_export_answers_503_when_the_store_cannot_be_read(repo, monkeypatch):
    def broken(**kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(repo.alarms_db, "query_filtered", broken)
    with pytest.raises(HTTPException) as e:
        _export(repo)
    assert e.value.status_code == 503 and "disk" not in str(e.value.detail)
