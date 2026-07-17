"""Tests for claude_mode (privacy: how much of a task reaches Claude)."""

from __future__ import annotations

import json

import pytest

from quietdesk import service


async def _task_id_by_title_substr(db, substr: str) -> str:
    row = await (
        await db.execute("SELECT id FROM tasks WHERE title LIKE ?", (f"%{substr}%",))
    ).fetchone()
    return row["id"]


@pytest.mark.asyncio
async def test_default_claude_mode_from_fixtures_is_on_demand(db):
    # The Acme task is the one deliberate exception (it already has a live
    # session in the fixtures, so it demos claude_mode='auto' instead).
    task_id = await _task_id_by_title_substr(db, "#eng-updates")
    row = await (
        await db.execute("SELECT claude_mode, claude_mode_source FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    assert row["claude_mode"] == "on_demand"
    assert row["claude_mode_source"] == "auto"


@pytest.mark.asyncio
async def test_acme_fixture_task_demos_auto_mode(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    row = await (await db.execute("SELECT claude_mode FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert row["claude_mode"] == "auto"


@pytest.mark.asyncio
async def test_set_claude_mode_is_sticky_and_logs_correction(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    await service.set_claude_mode(db, task_id, "private")

    row = await (
        await db.execute("SELECT claude_mode, claude_mode_source FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    assert row["claude_mode"] == "private"
    assert row["claude_mode_source"] == "manual"

    corr = await (
        await db.execute(
            "SELECT after_json FROM corrections WHERE kind = 'claude_mode' AND task_id = ?", (task_id,)
        )
    ).fetchone()
    assert json.loads(corr["after_json"])["claude_mode"] == "private"


@pytest.mark.asyncio
async def test_set_claude_mode_rejects_invalid_value(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    with pytest.raises(service.ServiceError):
        await service.set_claude_mode(db, task_id, "public")


@pytest.mark.asyncio
async def test_set_claude_mode_rejects_unknown_task(db):
    with pytest.raises(service.ServiceError):
        await service.set_claude_mode(db, "does-not-exist", "auto")


@pytest.mark.asyncio
async def test_should_push_batch_update_only_true_for_auto(db):
    task_id = await _task_id_by_title_substr(db, "#eng-updates")  # default on_demand

    assert await service.should_push_batch_update(db, task_id) is False

    await service.set_claude_mode(db, task_id, "auto")
    assert await service.should_push_batch_update(db, task_id) is True

    await service.set_claude_mode(db, task_id, "private")
    assert await service.should_push_batch_update(db, task_id) is False


@pytest.mark.asyncio
async def test_resolve_default_claude_mode_source_default(db):
    await db.execute("UPDATE sources SET default_claude_mode = 'private' WHERE id = 'telegram:personal'")
    await db.commit()
    mode = await service.resolve_default_claude_mode(db, "telegram:personal")
    assert mode == "private"


@pytest.mark.asyncio
async def test_resolve_default_claude_mode_contact_override_wins(db):
    await db.execute("UPDATE sources SET default_claude_mode = 'auto' WHERE id = 'telegram:personal'")
    await db.execute(
        "INSERT INTO contacts (id, source, external_author_id, claude_mode_override) "
        "VALUES ('c-wife', 'telegram:personal', 'wife_tg', 'private')"
    )
    await db.commit()

    assert await service.resolve_default_claude_mode(db, "telegram:personal", "wife_tg") == "private"
    assert await service.resolve_default_claude_mode(db, "telegram:personal", "other_tg") == "auto"


@pytest.mark.asyncio
async def test_resolve_default_claude_mode_falls_back_to_on_demand_for_unknown_source(db):
    assert await service.resolve_default_claude_mode(db, "unknown:source") == "on_demand"
