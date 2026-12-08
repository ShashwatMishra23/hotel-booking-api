import logging
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.booking import router as booking_router
from app.booking import validate_stay
from app.console import router as console_router
from app.database import get_db
from app.log_events import configure_logging, log_event
from app.models import DailyInventory, RoomType

logger = logging.getLogger("hotel_booking.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    yield


app = FastAPI(title="Hotel Booking API", lifespan=lifespan)
app.include_router(booking_router)
app.include_router(console_router)

demo_directory = Path(__file__).with_name("demo")
app.mount("/demo/assets", StaticFiles(directory=demo_directory / "assets"), name="demo_assets")


@app.get("/demo", include_in_schema=False)
def booking_demo():
    return FileResponse(demo_directory / "index.html")


@app.middleware("http")
async def log_request(request: Request, call_next):
    request_id = uuid4().hex
    request.state.request_id = request_id
    fields = request.state.log_fields = {"request_id": request_id, "method": request.method}
    try:
        response = await call_next(request)
    except SQLAlchemyError as error:
        fields["error_type"] = type(error).__name__
        response = JSONResponse({"detail": "Internal Server Error"}, status_code=500)
    except Exception as error:
        log_event(logger, logging.ERROR, "api.request.failed", **fields, error_type=type(error).__name__)
        raise

    route = getattr(request.scope.get("route"), "path", None)
    response.headers["X-Request-ID"] = request_id
    failed = response.status_code >= 500
    log_event(
        logger,
        logging.ERROR if failed else logging.INFO,
        "api.request.failed" if failed else "api.request.completed",
        **fields,
        route=route,
        status_code=response.status_code,
    )
    return response


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/health/database")
def database_health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ok"}


@app.get("/room-types")
def list_room_types(db: Session = Depends(get_db)):
    room_types = db.scalars(select(RoomType).where(RoomType.active.is_(True)).order_by(RoomType.id)).all()
    return [
        {"id": room_type.id, "name": room_type.name, "description": room_type.description, "active": room_type.active}
        for room_type in room_types
    ]



@app.get("/availability", description="Availability is a snapshot and does not reserve rooms.")
def get_availability(
    room_type_id: int,
    check_in: date,
    check_out: date,
    db: Session = Depends(get_db),
) -> dict[str, int]:
    nights = validate_stay(check_in, check_out)

    statement = (
        select(
            func.count(DailyInventory.stay_date),
            func.min(DailyInventory.capacity - DailyInventory.reserved),
        )
        .select_from(RoomType)
        .outerjoin(
            DailyInventory,
            and_(
                DailyInventory.room_type_id == RoomType.id,
                DailyInventory.stay_date >= check_in,
                DailyInventory.stay_date < check_out,
            ),
        )
        .where(RoomType.id == room_type_id)
        .group_by(RoomType.id)
    )
    result = db.execute(statement).one_or_none()
    if result is None:
        raise HTTPException(status_code=404, detail="Room type not found")

    inventory_nights, available = result
    if inventory_nights != nights:
        raise HTTPException(status_code=404, detail="Inventory missing for one or more requested nights")

    return {"available": available}
