"""Regression tests; optional SQL tests use connection-local temporary tables only.

Run SQL coverage with TSAI_TEST_DATABASE=1 in the project's development environment.
"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from databases import Database
from fastapi import HTTPException
from pydantic import ValidationError

import writing
from backend import db
from settings import settings


class HeadingAndStyleTests(unittest.TestCase):
    def test_first_markdown_heading(self):
        for text in ("## 新标题\n正文", "\ufeff\n\n  ## 新标题 ##\n正文", "##\t新标题"):
            self.assertEqual(db.section_heading_from_content(text), "新标题")
        for text in ("### 小标题", "普通正文\n## 后面的标题", "", "```\n## 代码标题"):
            self.assertIsNone(db.section_heading_from_content(text))

    def test_shared_style_always_contains_current_requirement(self):
        context = writing._writing_style_context({"style_req": "清晰克制", "style_skills": "短句规则"})
        self.assertIn("清晰克制", context)
        self.assertIn("短句规则", context)
        self.assertIn("不得覆盖或违背当前要求", context)
        self.assertEqual(writing._writing_style_context({}), "")


@unittest.skipUnless(os.getenv("TSAI_TEST_DATABASE") == "1", "set TSAI_TEST_DATABASE=1 for temporary-table SQL tests")
class WritingSqlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        queue = patch.object(writing.learning, "enqueue", return_value=True)
        queue.start()
        self.addCleanup(queue.stop)
        # unittest uses separate asyncio tasks for setup and test methods. A forced
        # rollback connection keeps every query on the same temporary-table session.
        self.database = Database(settings.database_url, force_rollback=True)
        await asyncio.wait_for(self.database.connect(), timeout=10)
        self.addAsyncCleanup(self.database.disconnect)
        self.connection = self.database.connection()
        await self.connection.__aenter__()
        self.addAsyncCleanup(self.connection.__aexit__, None, None, None)
        self.db_patch = patch.object(db, "database", self.database)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        await self.database.execute("""CREATE TEMP TABLE writing_tasks (
            id TEXT PRIMARY KEY, user_id INT, session_id TEXT DEFAULT 'session', title TEXT DEFAULT '任务',
            word_count INT DEFAULT 0, style_req TEXT DEFAULT '旧风格', content_req TEXT DEFAULT '',
            outline TEXT DEFAULT '## 旧标题\n历史细纲', toc TEXT DEFAULT '## 旧标题',
            outline_updated_at TIMESTAMPTZ, toc_updated_at TIMESTAMPTZ,
            style_skills TEXT DEFAULT '旧手册', style_skills_updated_at TIMESTAMPTZ DEFAULT NOW(),
            author_habits TEXT DEFAULT '', style_source_text TEXT DEFAULT '', style_library_version BIGINT DEFAULT 0, reference_files JSONB DEFAULT '[]',
            created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW())""")
        await self.database.execute("""CREATE TEMP TABLE writing_sections (
            id TEXT PRIMARY KEY, task_id TEXT, section_index INT DEFAULT 0, heading TEXT DEFAULT '旧标题',
            style_enabled BOOLEAN DEFAULT TRUE, style_index_hash TEXT, sub_outline TEXT DEFAULT '', content TEXT DEFAULT '## 新标题\n保存的正文',
            word_count_target INT DEFAULT 0, status TEXT DEFAULT 'confirmed',
            last_generated_at TIMESTAMPTZ DEFAULT NOW(), outline_review_baseline TEXT, created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW())""")
        await self.database.execute("INSERT INTO writing_tasks (id, user_id) VALUES ('task', 7)")
        await self.database.execute("INSERT INTO writing_sections (id, task_id) VALUES ('section', 'task')")

    async def prepare_article(self):
        await self.database.execute("""CREATE TEMP TABLE writing_contents (
            id SERIAL PRIMARY KEY, task_id TEXT, content TEXT, version INT, created_at TIMESTAMP DEFAULT NOW())""")
        await db.save_writing_content("task", "独立全文")

    async def merge_request(self, version=1, confirmed=True):
        rows = await writing.list_sections("task", {"id": 7})
        return writing.MergeSectionsRequest(confirmed=confirmed, expected_version=version,
                                            section_revisions=[s["merge_revision"] for s in rows])

    async def test_independent_bodies_and_explicit_one_way_merge(self):
        await self.prepare_article()
        await self.database.execute("""INSERT INTO writing_sections
            (id, task_id, section_index, heading, status, content) VALUES
            ('draft','task',-1,'开篇','draft','开篇  '),
            ('skipped','task',1,'未写','pending','不能合并'),
            ('empty','task',2,'空白','draft','   '),
            ('archived','task',3,'归档','archived','归档正文')""")
        preview = await writing.get_full_content("task", {"id": 7})
        self.assertEqual(preview["skipped_headings"], ["未写", "空白"])
        self.assertEqual((await db.get_writing_content("task"))["content"], "独立全文")
        original_sections = await db.get_writing_sections("task")
        original_task = await db.get_writing_task("task", 7)
        request = await self.merge_request()
        merged = await writing.merge_sections("task", request, {"id": 7})
        self.assertEqual(merged, dict(preview, version=2))
        self.assertEqual(merged["content"], "开篇  \n\n## 新标题\n保存的正文")
        self.assertEqual((await db.get_writing_content("task"))["content"], merged["content"])
        self.assertEqual(await db.get_writing_sections("task"), original_sections)
        self.assertEqual(await db.get_writing_task("task", 7), original_task)
        with self.assertRaises(HTTPException) as err:
            await writing.merge_sections("task", request, {"id": 7})
        self.assertEqual(err.exception.status_code, 409)
        await writing.save_task_content("task", writing.SaveWritingContentRequest(
            content="## 全文自己的标题\n全文改稿", expected_version=2), {"id": 7})
        self.assertEqual(await db.get_writing_sections("task"), original_sections)
        await db.update_writing_section("draft", "task", content="## 改名\n分段改稿")
        task = await db.get_writing_task("task", 7)
        self.assertIn("## 改名", task["toc"])
        self.assertIn("## 改名", task["outline"])
        self.assertEqual((await db.get_writing_content("task"))["content"], "## 全文自己的标题\n全文改稿")

    async def test_merge_rejects_stale_sources_empty_or_unconfirmed_and_checks_permissions(self):
        await self.prepare_article()
        with self.assertRaises(ValidationError):
            await self.merge_request(confirmed="true")
        request = await self.merge_request()
        for payload, uid, status in [(await self.merge_request(confirmed=False), 7, 400),
                                     (request, 8, 403), (await self.merge_request(version=0), 7, 409)]:
            with self.assertRaises(HTTPException) as err:
                await writing.merge_sections("task", payload, {"id": uid})
            self.assertEqual(err.exception.status_code, status)
        await db.update_writing_section("section", "task", status="draft")
        await db.update_writing_section("section", "task", status="draft", content="修改后的段落")
        with self.assertRaises(HTTPException) as err:
            await writing.merge_sections("task", request, {"id": 7})
        self.assertEqual(err.exception.status_code, 409)
        await db.update_writing_section("section", "task", content="  ")
        with self.assertRaises(HTTPException) as err:
            await writing.merge_sections("task", await self.merge_request(), {"id": 7})
        self.assertEqual(err.exception.status_code, 400)
        self.assertEqual(await writing.get_task_content("task", {"id": 7}), {"content": "独立全文", "version": 1})

    async def test_pending_format_and_stale_save_cannot_undo_merge(self):
        await self.prepare_article()
        async def merge_during_format(*args):
            await writing.merge_sections("task", await self.merge_request(), {"id": 7})
            return "旧排版"
        with patch.object(writing.asyncio, "to_thread", side_effect=merge_during_format):
            with self.assertRaises(HTTPException) as err:
                await writing.format_content("task", {"id": 7}, expected_version=1)
        self.assertEqual(err.exception.status_code, 409)
        with self.assertRaises(HTTPException) as err:
            await writing.save_task_content("task", writing.SaveWritingContentRequest(
                content="旧全文修改", expected_version=1), {"id": 7})
        self.assertEqual(err.exception.status_code, 409)
        self.assertEqual(await writing.get_task_content("task", {"id": 7}),
                         {"content": "## 新标题\n保存的正文", "version": 2})

    async def test_content_write_syncs_heading_without_losing_legacy_outline(self):
        await db.update_writing_section("section", "task", status="draft")
        await db.update_writing_section("section", "task", content="\n## 改后的标题\n新正文", status="draft")
        section = await db.get_writing_section("section", "task")
        task = await db.get_writing_task("task", 7)
        self.assertEqual(section["heading"], "改后的标题")
        self.assertEqual(section["sub_outline"], "历史细纲")
        self.assertEqual(section["status"], "draft")
        self.assertIn("## 改后的标题\n历史细纲", task["outline"])
        self.assertEqual(task["toc"], "## 改后的标题")
        self.assertGreaterEqual(section["last_generated_at"], task["outline_updated_at"])

    async def test_confirmation_repairs_existing_mismatch(self):
        with patch.object(writing, "_check_outline_drift", new_callable=AsyncMock) as review:
            result = await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
        section = await db.get_writing_section("section", "task")
        self.assertEqual(section["heading"], "新标题")
        self.assertEqual(section["content"], "## 新标题\n保存的正文")
        self.assertEqual(result["heading_synced"]["new"], "新标题")
        review.assert_not_awaited()  # No other chapter, no extra model call.

    async def test_local_outline_review_repairs_title_preserves_body_and_status(self):
        await writing.apply_outline_review("task", "section",
            writing.ApplyOutlineReviewRequest(scope="section", section_suggestion="新的细纲"), {"id": 7})
        section = await db.get_writing_section("section", "task")
        task = await db.get_writing_task("task", 7)
        self.assertEqual(section["heading"], "新标题")
        self.assertEqual(section["sub_outline"], "新的细纲")
        self.assertEqual(section["status"], "confirmed")
        self.assertEqual(section["content"], "## 新标题\n保存的正文")
        self.assertEqual(task["toc"], "## 新标题")
        self.assertGreaterEqual(section["last_generated_at"], task["outline_updated_at"])

    async def test_explicit_heading_is_respected_and_plain_text_is_not_a_title(self):
        await db.update_writing_section("section", "task", status="draft")
        await db.update_writing_section("section", "task", content="普通正文", heading="指定标题")
        self.assertEqual((await db.get_writing_section("section", "task"))["heading"], "指定标题")
        await db.update_writing_section("section", "task", content="普通正文\n## 内文标题")
        self.assertEqual((await db.get_writing_section("section", "task"))["heading"], "指定标题")

    async def test_style_change_invalidates_old_handbook_atomically(self):
        await db.update_writing_task("task", 7, style_req="新风格")
        task = await db.get_writing_task("task", 7)
        self.assertEqual(task["style_req"], "新风格")
        self.assertEqual(task["style_skills"], "")
        self.assertIsNone(task["style_skills_updated_at"])
        self.assertFalse(await db.update_style_skills("task", "旧蒸馏结果", expected_style_req="旧风格", expected_source_text=""))
        self.assertEqual((await db.get_writing_task("task", 7))["style_skills"], "")

    async def test_source_change_also_invalidates_and_rejects_old_result(self):
        await db.update_writing_task("task", 7, style_source_text="新参考原文")
        self.assertFalse(await db.update_style_skills("task", "旧结果", expected_style_req="旧风格", expected_source_text=""))
        self.assertEqual((await db.get_writing_task("task", 7))["style_skills"], "")

    async def test_unchanged_style_keeps_handbook_without_model_call(self):
        with patch.object(writing, "_style_handbook_chunks") as stream:
            result = await writing._save_task_settings("task", 7, {"style_req": "旧风格"})
        self.assertIsNone(result)
        stream.assert_not_called()
        self.assertEqual((await db.get_writing_task("task", 7))["style_skills"], "旧手册")

    async def test_save_style_automatically_distills_and_chat_reads_it(self):
        async def chunks(task):
            self.assertEqual(task["style_req"], "新风格")
            self.assertEqual(task["style_skills"], "")
            yield "新手册"
        with patch.object(writing, "_style_handbook_chunks", side_effect=chunks):
            result = await writing.patch_task("task", writing.UpdateWritingTaskRequest(style_req="新风格"), {"id": 7})
        self.assertEqual(result["style_distillation"]["status"], "ready")
        with patch.object(writing, "save_message", new_callable=AsyncMock), \
             patch.object(writing, "get_context", new_callable=AsyncMock, return_value=[]), \
             patch.object(writing, "generate_writing_chat_reply", new_callable=AsyncMock, return_value="答复") as chat:
            await writing.section_chat("task", "section", "怎样改写？", {"id": 7})
        self.assertIn("新风格", chat.call_args.args[0])
        self.assertIn("新手册", chat.call_args.args[0])
        self.assertNotIn("旧手册", chat.call_args.args[0])

    async def test_failed_or_empty_distillation_uses_new_raw_style(self):
        async def failed(task):
            yield "部分未完成的手册"
            raise TimeoutError()
        with patch.object(writing, "_style_handbook_chunks", side_effect=failed):
            result = await writing._save_task_settings("task", 7, {"style_req": "新风格"})
        task = await db.get_writing_task("task", 7)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(task["style_skills"], "")
        self.assertIn("新风格", writing._writing_style_context(task))
        self.assertNotIn("旧手册", writing._writing_style_context(task))

    async def test_later_style_edit_wins_over_in_flight_distillation(self):
        async def chunks(task):
            await db.update_writing_task("task", 7, style_req="后来保存的风格")
            yield "较早的结果"
        with patch.object(writing, "_style_handbook_chunks", side_effect=chunks):
            result = await writing._save_task_settings("task", 7, {"style_req": "先保存的风格"})
        task = await db.get_writing_task("task", 7)
        self.assertEqual(result["status"], "superseded")
        self.assertEqual(task["style_req"], "后来保存的风格")
        self.assertEqual(task["style_skills"], "")

    async def test_clearing_style_cannot_revive_old_handbook(self):
        with patch.object(writing, "_style_handbook_chunks") as stream:
            result = await writing._save_task_settings("task", 7, {"style_req": ""})
        self.assertEqual(result["status"], "cleared")
        stream.assert_not_called()
        self.assertEqual((await db.get_writing_task("task", 7))["style_skills"], "")

    async def test_ai_generation_uses_current_style_and_syncs_its_title(self):
        await db.update_writing_section("section", "task", status="draft")
        await db.update_writing_task("task", 7, style_req="新风格")
        await db.update_style_skills("task", "新手册", expected_style_req="新风格", expected_source_text="")
        async def chunks():
            yield SimpleNamespace(text="## AI 新标题\n新正文", candidates=[SimpleNamespace(finish_reason="STOP")])
        with patch.object(settings, "writing_generation_provider", "gemini"), \
             patch.object(writing.client.aio.models, "generate_content_stream", new_callable=AsyncMock,
                          return_value=chunks()) as model:
            response = await writing.generate_section_content("task", "section", {"id": 7})
            async for _ in response.body_iterator:
                pass
        prompt = model.call_args.kwargs["contents"]
        self.assertIn("新风格", prompt)
        self.assertIn("新手册", prompt)
        self.assertNotIn("旧手册", prompt)
        self.assertEqual((await db.get_writing_section("section", "task"))["heading"], "AI 新标题")

    async def test_long_review_warns_without_preventing_confirmation(self):
        await self.database.execute(
            "UPDATE writing_sections SET outline_review_baseline='原来内容', content=:text",
            {"text": "## 长章\n" + "文" * 12001})
        with patch.object(writing, "_check_outline_drift") as review:
            result = await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
        self.assertIn("12000", result["review_notice"])
        self.assertEqual((await db.get_writing_section("section", "task"))["status"], "confirmed")
        review.assert_not_awaited()

    async def test_stale_generation_cannot_overwrite_later_edit(self):
        section = await db.get_writing_section("section", "task")
        await self.database.execute("UPDATE writing_sections SET updated_at=NOW()+INTERVAL '1 second', content='新正文'")
        self.assertFalse(await db.update_writing_section("section", "task",
                         expected_revision=section["updated_at"], content="过时结果"))
        self.assertEqual((await db.get_writing_section("section", "task"))["content"], "新正文")

    async def test_formatter_title_is_synced(self):
        await db.update_writing_section("section", "task", status="draft")
        with patch.object(writing, "_format_markdown_sync", return_value="## 排版新标题\n正文"):
            await writing.format_section_content("task", "section", {"id": 7})
        self.assertEqual((await db.get_writing_section("section", "task"))["heading"], "排版新标题")
        self.assertEqual((await db.get_writing_task("task", 7))["toc"], "## 排版新标题")

    async def test_manual_distillation_reports_stale_write_as_error(self):
        async def chunks(task):
            await db.update_writing_task("task", 7, style_req="更新的风格")
            yield "过时手册"
        with patch.object(writing, "_style_handbook_chunks", side_effect=chunks):
            response = await writing.distill_style("task", {"id": 7})
            events = "".join([item async for item in response.body_iterator])
        self.assertIn("[ERROR]", events)
        self.assertEqual((await db.get_writing_task("task", 7))["style_skills"], "")

    async def test_confirm_toggle_without_edits_never_calls_review_model(self):
        with patch.object(writing, "_check_outline_drift", new_callable=AsyncMock) as review:
            for status in ("confirmed", "draft", "confirmed", "draft", "confirmed"):
                result = await writing.patch_section("task", "section", writing.UpdateSectionRequest(status=status), {"id": 7})
                self.assertIsNone(result["outline_review"])
        review.assert_not_awaited()
        section = await db.get_writing_section("section", "task")
        self.assertEqual(section["outline_review_baseline"], section["content"])

    async def test_small_edits_skip_review_and_survive_a_second_confirmation(self):
        old = "## 旧标题\n### 小标题\n" + "作者已经确认的正文内容。" * 200
        await self.database.execute(
            "UPDATE writing_sections SET content=:text, outline_review_baseline=:text WHERE id='section'", {"text": old})
        with patch.object(writing, "_check_outline_drift", new_callable=AsyncMock) as review:
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="draft"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(expected_revision=(await db.get_writing_section("section", "task"))["updated_at"], content=old + "仅增加几个字。"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="draft"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
        review.assert_not_awaited()

    async def test_material_change_review_is_not_repeated(self):
        old = "## 旧标题\n" + "甲" * 1500
        new = "## 旧标题\n" + "乙" * 1500
        await self.database.execute(
            "UPDATE writing_sections SET content=:text, outline_review_baseline=:text WHERE id='section'", {"text": old})
        with patch.object(writing, "_check_outline_drift", new_callable=AsyncMock, return_value=None) as review:
            await db.update_writing_section("section", "task", status="draft")
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(expected_revision=(await db.get_writing_section("section", "task"))["updated_at"], content=new, status="draft"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="draft"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
        review.assert_awaited_once()
        self.assertEqual(review.call_args.kwargs["previous_content"], old)

    async def test_local_review_does_not_update_other_sections_and_rejects_stale_proposals(self):
        await self.database.execute("INSERT INTO writing_sections (id, task_id, sub_outline) VALUES ('other', 'task', '其它段的原细纲')")
        await writing.apply_outline_review("task", "section", writing.ApplyOutlineReviewRequest(
            scope="section", section_suggestion="当前段的新细纲", retrofits=[{"section_id": "other", "new_sub_outline": "不应写入"}]), {"id": 7})
        self.assertEqual((await db.get_writing_section("other", "task"))["sub_outline"], "其它段的原细纲")
        with self.assertRaises(writing.HTTPException) as error:
            await writing.apply_outline_review("task", "section", writing.ApplyOutlineReviewRequest(
                scope="section", section_suggestion="过期建议", review_content_hash=writing._review_hash("旧正文")), {"id": 7})
        self.assertEqual(error.exception.status_code, 409)

    @unittest.skipUnless(os.path.exists("docs/old_edit.md") and os.path.exists("docs/new_edit.md"), "user reproduction is local-only")
    async def test_user_edit_files_through_save_and_reconfirm_routes(self):
        from pathlib import Path
        old = Path("docs/old_edit.md").read_text()
        new = Path("docs/new_edit.md").read_text()
        await self.database.execute(
            "UPDATE writing_sections SET content=:text, outline_review_baseline=:text, heading=:heading WHERE id='section'",
            {"text": old, "heading": db.section_heading_from_content(old)})
        with patch.object(writing, "_check_outline_drift", new_callable=AsyncMock) as review:
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="draft"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(expected_revision=(await db.get_writing_section("section", "task"))["updated_at"], content=new), {"id": 7})
            first = await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
            await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="draft"), {"id": 7})
            second = await writing.patch_section("task", "section", writing.UpdateSectionRequest(status="confirmed"), {"id": 7})
        review.assert_not_awaited()
        self.assertIsNone(first["outline_review"])
        self.assertIsNone(second["outline_review"])
        self.assertEqual((await db.get_writing_section("section", "task"))["content"], new)


if __name__ == "__main__":
    unittest.main()
