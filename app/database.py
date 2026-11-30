import os
from functools import lru_cache

from dotenv import load_dotenv
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

load_dotenv()


class Base(DeclarativeBase):
    pass


def get_database_url():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is not configured")
    return database_url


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
