"""Chat edits use a separate user decision, never an instruction from the model."""
import os
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from databases import Database
from fastapi import HTTPException
from pydantic import ValidationError

import writing
from backend import db, writing_previews as previews
from settings import settings


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_or_locked_updates_never_become_previews(self):
        for answer in ("[SECTION_UPDATE_START]partial",
                       "[SECTION_UPDATE_START] [SECTION_UPDATE_END]",
                       "[WRITING_UPDATE_START]wrong[WRITING_UPDATE_END]",
                       "[SECTION_UPDATE_START]a[SECTION_UPDATE_END]" * 2,
                       "[SECTION_UPDATE_START]old[SECTION_UPDATE_END]"):
            result = await previews.preview_reply("t", "s", {"content": "old"}, answer)
            self.assertNotIn("preview", result)
            self.assertNotIn("UPDATE_START", result["answer"])
        for status in ("confirmed", "archived"):
            result = await previews.preview_reply("t", "s", {"status": status},
                                                  "[SECTION_UPDATE_START]new[SECTION_UPDATE_END]")
            self.assertNotIn("preview", result)

    async def test_explicit_boolean_and_ownership_required(self):
        for data in ({}, {"confirmed": "true"}, {"confirmed": 1}):
            with self.assertRaises(ValidationError):
                writing.PreviewDecision(**data)
        with patch.object(writing, "writing_task_owned_by", return_value=False), \
             patch.object(previews, "decide") as decide:
            with self.assertRaises(HTTPException) as error:
                await writing.decide_chat_preview("t", uuid.uuid4(), writing.PreviewDecision(confirmed=True), {"id": 2})
            self.assertEqual(error.exception.status_code, 403)
            decide.assert_not_called()


@unittest.skipUnless(os.getenv("TSAI_TEST_DATABASE") == "1", "Uses local temporary tables")
class PreviewSqlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        database = Database(settings.database_url, force_rollback=True)
        await database.connect()
        self.addAsyncCleanup(database.disconnect)
        p = patch.object(db, "database", database)
        p.start()
        self.addCleanup(p.stop)
        await database.execute("""CREATE TEMP TABLE writing_tasks (
            id UUID PRIMARY KEY, user_id INT, outline TEXT DEFAULT '', toc TEXT DEFAULT '',
            outline_updated_at TIMESTAMPTZ, toc_updated_at TIMESTAMPTZ, updated_at TIMESTAMPTZ)""")
        await database.execute("""CREATE TEMP TABLE writing_contents (
            id SERIAL PRIMARY KEY, task_id UUID, content TEXT, version INTEGER, created_at TIMESTAMP DEFAULT NOW())""")
        await database.execute("""CREATE TEMP TABLE writing_sections (
            id UUID PRIMARY KEY, task_id UUID, section_index INTEGER DEFAULT 1, heading TEXT DEFAULT '标题',
            content TEXT DEFAULT '原正文', status TEXT DEFAULT 'draft', sub_outline TEXT DEFAULT '细纲', style_enabled BOOLEAN DEFAULT TRUE, style_index_hash TEXT,
            word_count_target INTEGER DEFAULT 0, outline_review_baseline TEXT, last_generated_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW())""")
        await database.execute("CREATE TEMP TABLE messages(writing_preview UUID, writing_decision TEXT)")
        await database.execute(previews.PREVIEW_SCHEMA.replace("CREATE TABLE", "CREATE TEMP TABLE"))
        self.task, self.section = str(uuid.uuid4()), str(uuid.uuid4())
        await database.execute("INSERT INTO writing_tasks (id,user_id) VALUES (:t,7)", {"t": self.task})
        await database.execute("INSERT INTO writing_sections (id,task_id) VALUES (:s,:t)",
                               {"s": self.section, "t": self.task})
        await db.save_writing_content(self.task, "全文原文")

    async def offer(self, section=True):
        task = dict(session_id="session", title="文章", content_req="", outline="", word_count=2000)
        scope = "SECTION" if section else "WRITING"
        answer = f"改写开头。[{scope}_UPDATE_START]## 新标题\n建议稿[{scope}_UPDATE_END]"
        with patch.object(writing, "get_writing_task", return_value=task), \
             patch.object(writing, "get_context", return_value=[]), \
             patch.object(writing, "save_message", new_callable=AsyncMock) as save, \
             patch.object(writing, "generate_writing_chat_reply", return_value=answer):
            result = (await writing.section_chat(self.task, self.section, "好的", {"id": 7}) if section
                      else await writing.writing_task_chat(self.task, "确认", {"id": 7}))
            self.assertNotIn("UPDATE_START", result["answer"])
            self.assertNotIn("建议稿", save.await_args.args[-1])
            self.assertEqual(result["preview"]["content"], "## 新标题\n建议稿")
            return result["preview"]

    async def decide(self, preview, confirmed=True, **changes):
        payload = dict(section_id=preview["section_id"], confirmed=confirmed, content=preview["content"])
        payload.update(changes)
        return await writing.decide_chat_preview(self.task, uuid.UUID(preview["id"]),
                                                  writing.PreviewDecision(**payload), {"id": 7})

    async def test_section_has_no_write_until_click_then_uses_author_save(self):
        preview = await self.offer()
        self.assertEqual((await db.get_writing_section(self.section, self.task))["content"], "原正文")
        self.assertTrue((await self.decide(preview))["saved"])
        row = await db.get_writing_section(self.section, self.task)
        self.assertEqual(row["content"], preview["content"])
        self.assertEqual(row["heading"], "新标题")
        self.assertEqual(row["status"], "draft")
        self.assertEqual(row["outline_review_baseline"], "原正文")
        with self.assertRaises(HTTPException):
            await self.decide(preview)

    async def test_article_cancel_and_replay(self):
        original = await self.offer(False)
        self.assertFalse((await self.decide(original, False))["saved"])
        with self.assertRaises(HTTPException):
            await self.decide(original)
        second = await self.offer(False)
        self.assertEqual((await db.get_writing_content(self.task))["version"], 1)
        self.assertEqual((await self.decide(second))["version"], 2)
        self.assertEqual((await db.get_writing_content(self.task))["content"], second["content"])

    async def test_stale_and_mismatched_confirmations_fail(self):
        preview = await self.offer()
        for change in ({"section_id": None}, {"section_id": str(uuid.uuid4())}, {"content": "其他文字"}):
            with self.assertRaises(HTTPException) as error:
                await self.decide(preview, **change)
            self.assertEqual(error.exception.status_code, 409)
        newer = await self.offer()
        with self.assertRaises(HTTPException):
            await self.decide(preview)
        await db.update_writing_section(self.section, self.task, content="作者的新正文")
        with self.assertRaises(HTTPException):
            await self.decide(newer)
        self.assertEqual((await db.get_writing_section(self.section, self.task))["content"], "作者的新正文")
        whole = await self.offer(False)
        await db.save_writing_content(self.task, "新全文")
        with self.assertRaises(HTTPException):
            await self.decide(whole)
        self.assertEqual((await db.get_writing_content(self.task))["content"], "新全文")

    async def test_confirmed_while_waiting_and_expiry(self):
        preview = await self.offer()
        await db.update_writing_section(self.section, self.task, status="confirmed")
        with self.assertRaises(HTTPException):
            await self.decide(preview)
        whole = await self.offer(False)
        await db.database.execute("UPDATE writing_chat_previews SET expires_at=NOW()-INTERVAL '1 second'")
        with self.assertRaises(HTTPException):
            await self.decide(whole)
