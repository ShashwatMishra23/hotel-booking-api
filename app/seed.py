"""Insert missing development room types. Run with python -m app.seed."""

from sqlalchemy.dialects.postgresql import insert

from app.database import get_session_factory
from app.models import RoomType


ROOM_TYPES = [
    {"name": "standard", "description": "A comfortable standard room.", "active": True},
    {"name": "deluxe", "description": "A spacious deluxe room.", "active": True},
    {"name": "suite", "description": "A suite with additional space.", "active": True},
]


def main():
    statement = insert(RoomType).values(ROOM_TYPES).on_conflict_do_nothing(index_elements=["name"])
    with get_session_factory()() as session:
        session.execute(statement)
        session.commit()
    print("Development room types seeded.")


if __name__ == "__main__":
    main()
