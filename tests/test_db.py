"""DB-функції проти тимчасової SQLite (реальний SQLAlchemy, без моків)."""
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession

import db.db_interaction as dbi


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite3'}")
    monkeypatch.setattr(dbi, "engine", engine)
    monkeypatch.setattr(dbi, "async_session", async_sessionmaker(engine, class_=AsyncSession))
    await dbi.init_db()
    yield dbi
    await engine.dispose()


async def test_monitoring_flag_roundtrip(db):
    assert await db.get_active_monitoring_users() == []

    await db.set_monitoring_active(42, True)
    await db.set_monitoring_active(42, True)   # повторне увімкнення не дублює і не падає
    await db.set_monitoring_active(7, True)
    assert sorted(await db.get_active_monitoring_users()) == [7, 42]

    await db.set_monitoring_active(42, False)
    assert await db.get_active_monitoring_users() == [7]


async def test_enabling_creates_user_row(db):
    await db.set_monitoring_active(42, True)
    async with db.async_session() as s:
        assert (await s.execute(select(db.User.id))).scalars().all() == [42]


async def test_disabling_unknown_user_is_noop(db):
    await db.set_monitoring_active(999, False)
    assert await db.get_active_monitoring_users() == []


async def _old_db(tmp_path, monkeypatch):
    """БД як до цієї версії: є user_table і user_session, немає active_monitoring."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.sqlite3'}")
    async with engine.begin() as conn:
        await conn.run_sync(dbi.User.__table__.create)
        await conn.run_sync(dbi.UserSession.__table__.create)
    monkeypatch.setattr(dbi, "engine", engine)
    monkeypatch.setattr(dbi, "async_session", async_sessionmaker(engine, class_=AsyncSession))
    return engine


async def test_first_start_on_old_db_seeds_users_with_kpp(tmp_path, monkeypatch):
    """Перший деплой: таблиці ще не було — увімкнений вважається у всіх, хто має КПП."""
    engine = await _old_db(tmp_path, monkeypatch)
    await dbi.set_user_threshold_database(42, 3600, 17, 167)
    await dbi.set_user_threshold_database(42, 600, 14, 167)    # два КПП — один рядок
    await dbi.set_user_threshold_database(7, 600, 86, 98)
    await dbi.add_user_if_not_exists_simple(5)                 # без КПП — не відновлюємо

    await dbi.init_db()

    assert sorted(await dbi.get_active_monitoring_users()) == [7, 42]
    # старі дані на місці
    assert len(await dbi.get_user_thresholds_database(42)) == 2
    await engine.dispose()


async def test_seeding_happens_only_once(tmp_path, monkeypatch):
    """Після першого старту зупинка моніторингу має пережити наступні рестарти."""
    engine = await _old_db(tmp_path, monkeypatch)
    await dbi.set_user_threshold_database(42, 3600, 17, 167)
    await dbi.init_db()

    await dbi.set_monitoring_active(42, False)   # користувач натиснув «Зупинити»
    await dbi.init_db()                          # наступний рестарт

    assert await dbi.get_active_monitoring_users() == []
    await engine.dispose()


async def test_fresh_db_seeds_nothing(db):
    """Нова БД: таблиця створюється порожньою; КПП, додані потім, не вмикають моніторинг."""
    assert await db.get_active_monitoring_users() == []
    await db.set_user_threshold_database(42, 3600, 17, 167)
    await db.init_db()
    assert await db.get_active_monitoring_users() == []
