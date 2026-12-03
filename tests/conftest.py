import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


@pytest.fixture
def db_session():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to a dedicated migrated PostgreSQL test database")
    engine = create_engine(database_url)
    try:
        if engine.dialect.name != "postgresql":
            pytest.fail("TEST_DATABASE_URL must point to PostgreSQL")
        with engine.connect() as connection:
            transaction = connection.begin()
            with Session(bind=connection) as session:
                try:
                    yield session
                finally:
                    transaction.rollback()
    finally:
        engine.dispose()
