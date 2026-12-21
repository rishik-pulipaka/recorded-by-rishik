from sqlmodel import SQLModel, create_engine, Session
from app.config import settings

engine = create_engine(
    settings.DATABASE_URL,
    echo=settings.ENVIRONMENT == "development",
    pool_pre_ping=True,
)


def create_db_and_tables() -> None:
    SQLModel.metadata.create_all(engine)
    # DB-level append-only guard for the audit log (idempotent).
    from app.db_triggers import ensure_booking_event_triggers

    ensure_booking_event_triggers(engine)


def get_session():
    with Session(engine) as session:
        yield session
