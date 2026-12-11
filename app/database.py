import os
from functools import lru_cache

from dotenv import load_dotenv
from fastapi import HTTPException
from sqlalchemy import URL, create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

load_dotenv()


class Base(DeclarativeBase):
    pass


def get_database_url() -> str | URL:
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return database_url
    postgres_host = os.getenv("BOOKING_POSTGRES_HOST")
    if postgres_host:
        return URL.create(
            "postgresql+psycopg",
            username=os.getenv("POSTGRES_USER"),
            password=os.getenv("POSTGRES_PASSWORD"),
            host=postgres_host,
            port=int(os.getenv("BOOKING_POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB"),
        )
    raise ValueError("DATABASE_URL is not configured")


@lru_cache
def get_session_factory():
    engine = create_engine(get_database_url(), pool_pre_ping=True, hide_parameters=True)
    return sessionmaker(bind=engine)


def get_db():
    try:
        session = get_session_factory()()
    except (SQLAlchemyError, ValueError, ImportError):
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    try:
        yield session
    finally:
        session.close()
