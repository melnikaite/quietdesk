from __future__ import annotations

import sys
from pathlib import Path

import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quietdesk.storage import connect  # noqa: E402
from scripts.generate_fixtures import main as generate_fixtures_main  # noqa: E402


@pytest_asyncio.fixture
async def db(tmp_path):
    """A fresh aiosqlite connection to a scratch DB seeded via the fixture
    generator, isolated per test via tmp_path."""
    db_path = tmp_path / "test.db"
    await generate_fixtures_main(db_path, reset=True)
    conn = await connect(db_path)
    try:
        yield conn
    finally:
        await conn.close()
