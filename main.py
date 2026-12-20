from contextlib import asynccontextmanager
from datetime import datetime, timezone
import secrets
import string
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from sqlalchemy import DateTime, ForeignKey, Integer, String, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

DATABASE_URL = "sqlite+aiosqlite:///./shortener.db"
ALPHABET = string.ascii_letters + string.digits

engine = create_async_engine(DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class ShortURL(Base):
    __tablename__ = "short_urls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    clicks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    events: Mapped[list["ClickEvent"]] = relationship(
        back_populates="short_url",
        cascade="all, delete-orphan",
    )


class ClickEvent(Base):
    __tablename__ = "click_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    short_url_id: Mapped[int] = mapped_column(
        ForeignKey("short_urls.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    user_agent: Mapped[str | None] = mapped_column(String(512))
    referer: Mapped[str | None] = mapped_column(String(512))
    clicked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    short_url: Mapped["ShortURL"] = relationship(back_populates="events")


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


app = FastAPI(title="FastAPI URL Shortener", lifespan=lifespan)


async def get_db() -> AsyncSession:
    async with SessionLocal() as session:
        yield session


class ShortenRequest(BaseModel):
    url: HttpUrl
    custom_code: str | None = Field(
        default=None,
        min_length=3,
        max_length=16,
        pattern=r"^[A-Za-z0-9_-]+$",
    )


class ShortenResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    short_url: str
    target_url: str
    clicks: int
    created_at: datetime


class StatsResponse(BaseModel):
    code: str
    target_url: str
    clicks: int
    created_at: datetime
    recent_referers: list[str]


def generate_code(length: int = 7) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def validate_url_scheme(url: HttpUrl) -> str:
    parsed = urlparse(str(url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Only http/https URLs are supported.")
    return str(url)


@app.post("/shorten", response_model=ShortenResponse, status_code=status.HTTP_201_CREATED)
async def create_short_url(
    payload: ShortenRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    target_url = validate_url_scheme(payload.url)

    if payload.custom_code:
        record = ShortURL(code=payload.custom_code, target_url=target_url)
        db.add(record)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=409, detail="Custom code is already in use.")
        await db.refresh(record)
    else:
        for _ in range(5):
            record = ShortURL(code=generate_code(), target_url=target_url)
            db.add(record)
            try:
                await db.commit()
                await db.refresh(record)
                break
            except IntegrityError:
                await db.rollback()
        else:
            raise HTTPException(status_code=500, detail="Could not allocate a unique code.")

    base_url = str(request.base_url).rstrip("/")
    return ShortenResponse(
        code=record.code,
        short_url=f"{base_url}/{record.code}",
        target_url=record.target_url,
        clicks=record.clicks,
        created_at=record.created_at,
    )


@app.get("/{code}")
async def redirect_to_target(
    code: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    stmt = select(ShortURL).where(ShortURL.code == code)
    record = (await db.execute(stmt)).scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=404, detail="Short URL not found.")

    await db.execute(
        ShortURL.__table__.update()
        .where(ShortURL.id == record.id)
        .values(clicks=func.coalesce(ShortURL.clicks, 0) + 1)
    )
    db.add(
        ClickEvent(
            short_url_id=record.id,
            user_agent=request.headers.get("user-agent"),
            referer=request.headers.get("referer"),
        )
    )
    await db.commit()

    return RedirectResponse(url=record.target_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@app.get("/stats/{code}", response_model=StatsResponse)
async def get_stats(code: str, db: AsyncSession = Depends(get_db)):
    stmt = select(ShortURL).where(ShortURL.code == code)
    record = (await db.execute(stmt)).scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=404, detail="Short URL not found.")

    events_stmt = (
        select(ClickEvent.referer)
        .where(ClickEvent.short_url_id == record.id, ClickEvent.referer.is_not(None))
        .order_by(ClickEvent.clicked_at.desc())
        .limit(10)
    )
    referers = [row[0] for row in (await db.execute(events_stmt)).all() if row[0]]

    return StatsResponse(
        code=record.code,
        target_url=record.target_url,
        clicks=record.clicks,
        created_at=record.created_at,
        recent_referers=referers,
    )
