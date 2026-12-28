import os, uuid
from datetime import datetime, timezone
from dotenv import load_dotenv
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, mapped_column as col, sessionmaker

load_dotenv()


def now():
    return datetime.now(timezone.utc)


def uid():
    return str(uuid.uuid4())


url = os.getenv("DATABASE_URL", "sqlite:///./syntrix.db").replace(
    "postgresql://", "postgresql+psycopg://"
)
pg = url.startswith("postgresql")
engine = sa.create_engine(
    url,
    pool_pre_ping=True,
    hide_parameters=True,
    **(
        dict(
            pool_size=3,
            max_overflow=1,
            pool_timeout=5,
            connect_args={
                "connect_timeout": 5,
                "sslmode": os.getenv("PGSSLMODE", "require"),
            },
        )
        if pg
        else {}
    ),
)


if pg:
    # Poolers may discard startup options. Keep every transaction out of public.
    @sa.event.listens_for(engine, "begin")
    def set_private_schema(conn):
        conn.exec_driver_sql("SET LOCAL search_path TO syntrix")


Session = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


J = sa.JSON().with_variant(JSONB, "postgresql")
T = sa.DateTime(timezone=True)
N = sa.Numeric(24, 10)


def pk():
    return col(sa.String, primary_key=True, default=uid)


def fk(name, nullable=False):
    return col(sa.String, sa.ForeignKey(name + ".id"), nullable=nullable, index=True)


class Workspace(Base):
    __tablename__ = "workspaces"
    id = col(sa.String, primary_key=True)
    role = col(sa.String, nullable=False)


class Pref(Base):
    __tablename__ = "workspace_preferences"
    id = col(sa.String, sa.ForeignKey("workspaces.id"), primary_key=True)
    data = col(J, default=dict)


class Instrument(Base):
    __tablename__ = "instruments"
    id = col(sa.String, primary_key=True)
    broker_symbol = col(sa.String)
    meta = col(J, default=dict)


class Strategy(Base):
    __tablename__ = "strategies"
    id = col(sa.String, primary_key=True)


class Version(Base):
    __tablename__ = "strategy_versions"
    id = pk()
    strategy_id = fk("strategies")
    version = col(sa.Integer)
    __table_args__ = (sa.UniqueConstraint("strategy_id", "version"),)


class Setup(Base):
    __tablename__ = "trade_setups"
    id = pk()
    workspace = fk("workspaces")
    symbol = fk("instruments")
    strategy_version = fk("strategy_versions")
    direction = col(sa.String)
    state = col(sa.String, index=True)
    reason = col(sa.String)
    reference_open_at = col(T)
    created_at = col(T, default=now, index=True)
    updated_at = col(T, default=now, onupdate=now)
    confirmed_at = col(T)
    expires_at = col(T)
    raw_sl = col(N)
    effective_sl = col(N)
    cl = col(N)
    effective_tp = col(N)
    reset_count = col(sa.Integer, default=0)
    revision = col(sa.Integer, default=1)
    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}
    config_version = col(sa.Integer, default=1)
    config = col(J)
    checkpoint = col(J, default=dict)
    __table_args__ = (sa.CheckConstraint("direction in ('BUY','SELL')"),)


class Config(Base):
    __tablename__ = "setup_config_versions"
    id = pk()
    setup_id = fk("trade_setups")
    version = col(sa.Integer)
    data = col(J)
    created_at = col(T, default=now)
    __table_args__ = (sa.UniqueConstraint("setup_id", "version"),)


class Event(Base):
    __tablename__ = "trade_setup_events"
    sequence = col(sa.Integer, primary_key=True, autoincrement=True)
    id = col(sa.String, unique=True, default=uid)
    workspace = fk("workspaces")
    setup_id = fk("trade_setups")
    config_version = col(sa.Integer)
    reason = col(sa.String)
    occurred_at = col(T, index=True)
    recorded_at = col(T, default=now)
    dedup_key = col(sa.String, unique=True)
    source = col(sa.String)
    payload = col(J)


class Journal(Base):
    __tablename__ = "trade_journal"
    id = pk()
    workspace = fk("workspaces")
    setup_id = fk("trade_setups", True)
    symbol = fk("instruments")
    direction = col(sa.String)
    entry_at = col(T, index=True)
    price = col(N)
    volume = col(N)
    status = col(sa.String)
    exit_at = col(T)
    exit_price = col(N)
    net = col(N)
    revision = col(sa.Integer, default=1)
    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}
    data = col(J)
    __table_args__ = (
        sa.CheckConstraint("volume>0 AND price>0", name="ck_journal_positive"),
    )


class JournalImage(Base):
    __tablename__ = "journal_images"
    id = col(
        sa.String,
        sa.ForeignKey("trade_journal.id", ondelete="CASCADE"),
        primary_key=True,
    )
    jpeg = col(sa.LargeBinary, nullable=False)


class Audit(Base):
    __tablename__ = "audit_logs"
    id = pk()
    workspace = fk("workspaces")
    entity_id = col(sa.String)
    action = col(sa.String)
    data = col(J)
    created_at = col(T, default=now)
    key = col(sa.String, unique=True)


SYMBOLS = {
    k: os.getenv("SYMBOL_" + k, v)
    for k, v in zip(
        ["EURUSD", "GBPUSD", "NAS100", "US500"],
        ["EURUSD.m", "GBPUSD.m", "US100.std", "US500.std"],
    )
}
SLUGS = ["owner", "friend1", "friend2"]


def seed():
    with Session.begin() as s:
        for slug in SLUGS:
            if not s.get(Workspace, slug):
                s.add(Workspace(id=slug, role="owner" if slug == "owner" else "friend"))
                s.flush()
                s.add(
                    Pref(
                        id=slug,
                        data={
                            "timezone": os.getenv("DISPLAY_TIMEZONE", "Asia/Kolkata")
                        },
                    )
                )
        for k, v in SYMBOLS.items():
            s.merge(Instrument(id=k, broker_symbol=v))
        for interval in ("m15", "m1"):
            name = "candle_confirmation_" + interval
            s.merge(Strategy(id=name))
            s.flush()
            s.merge(Version(id=interval + "-v1", strategy_id=name, version=1))


if __name__ == "__main__":
    seed()
