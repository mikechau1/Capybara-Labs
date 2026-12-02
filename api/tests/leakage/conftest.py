"""The leakage suite's company: the seed sources (card M2-06), ingested through the real
pipeline (cards M2-04, M2-05, M4-07, M4-09) with the fake embedder, on the rolled-back test
database. The tickets come from the mock ticketing system loaded into the test database."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.sources import pipeline
from app.modules.sources.models import Source
from app.modules.sources.seed import seed


@pytest.fixture
def company(db: Session, ticket_system: str) -> Session:
    seed(db)
    for source in db.scalars(select(Source).order_by(Source.name)):
        report = pipeline.ingest_source(db, source, pipeline.connector_for(source))
        assert report.added, f"{source.name} ingested nothing"
    return db
