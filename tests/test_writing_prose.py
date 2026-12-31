import io
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from databases import Database
from fastapi import HTTPException, UploadFile

import writing
from backend import db, writing_chat, writing_limits as limits, writing_provider, writing_samples, writing_style
from settings import settings


class StyleTests(unittest.IsolatedAsyncioTestCase):
    async def test_ranked_style_and_scope(self):
        rows = [dict(id=i, section_index=i, heading="章节", status="confirmed",
                     content=f"定稿{i}。" + "文" * 2000) for i in range(100)]
        rows[0]["content"] = "战争场面"
        rows[1]["content"] = "草稿"
        rows[1]["status"] = "draft"
        rows[2]["content"] = "已删除"
        rows[2]["status"] = "archived"
        task = dict(title="战役", style_req="克制", style_skills="短句")
        with patch.object(writing_samples, "retrieve", return_value="风格片段"):
            for focus in (rows[-1], None):
                context = await writing_style.build(task, rows, focus, "如何写战争？")
                self.assertLess(len(context), 6000)
                for text in ("战争场面", "风格片段", "克制", "短句"):
                    self.assertIn(text, context)
                self.assertNotIn("草稿", context)
                self.assertNotIn("已删除", context)
                if focus:
                    self.assertNotIn("定稿99。", context)
                    self.assertLessEqual(context.count("定稿"), 4)

    async def test_whole_sample_is_covered(self):
        text = "序章" + ("甲" * 750 + "\n\n### 军事行动\n战争") * 20 + "最后一节"
        chunks = list(writing_samples.split_sample(text))
        self.assertIn("开篇", chunks[0][1])
        self.assertIn("收束", chunks[-1][1])
        self.assertTrue(chunks[-1][0].endswith("最后一节"))
        self.assertTrue(any("军事" in tags for _, tags in chunks))
        self.assertLessEqual(max(len(t) for t, _ in chunks), 900)

    async def test_oversize_body_stops_before_retrieval_or_generation(self):
        task = {"reference_files": ["file"], "title": "文章"}
        with patch.object(writing, "_ensure_task_owner"), patch.object(writing, "get_writing_task", return_value=task), \
             patch.object(writing, "get_writing_section", return_value={"content": "中" * (limits.SECTION+1)}), \
             patch.object(writing, "get_writing_content", return_value={"content": "中" * (limits.ARTICLE+1)}), \
             patch.object(writing, "get_embedding") as embed, patch.object(writing, "save_message") as save, \
             patch.object(writing, "generate_writing_chat_reply") as chat:
            for route, args in [(writing.generate_content, []), (writing.generate_section_content, ["sec"]),
                                (writing.writing_task_chat, ["消息"]), (writing.section_chat, ["sec", "消息"]),
                                (writing.format_section_content, ["sec"]), (writing.evaluate_content, ["sec"])]:
                with self.assertRaises(limits.InputLimit) as error:
                    await route("task", *args, user={"id": 7})
                self.assertEqual(error.exception.status_code, 413)
                self.assertIn("上限", error.exception.detail)
            embed.assert_not_awaited()
            save.assert_not_awaited()
            chat.assert_not_awaited()

    async def test_plan_limits(self):
        limits.check_body("甲" * limits.SECTION, True)
        with self.assertRaises(limits.InputLimit):
            writing._validate_plan(["文" * 32001])
        with self.assertRaises(limits.InputLimit):
            writing._validate_plan(["文" * 25000] * 5)
        with patch.object(writing, "_ensure_task_owner"), patch.object(writing, "get_writing_task",
             return_value={"outline": "## 标题\n" * 21}), patch.object(writing, "get_writing_content", return_value={}):
            with self.assertRaises(limits.InputLimit):
                await writing.generate_content("task", {"id": 7})

    async def test_tool_payload_checked_and_not_retried(self):
        with patch.object(writing_chat, "_codex_reply", side_effect=limits.InputLimit("搜索结果", 34000, 32000)), \
             patch.object(writing.client.aio.models, "generate_content") as gemini:
            with self.assertRaises(limits.InputLimit):
                await writing_chat.generate_writing_chat_reply("short", "rules")
            gemini.assert_not_called()

    async def test_failed_stream_never_saves_section(self):
        async def fail(prompt):
            yield "partial"
            raise ValueError()
        with patch.object(writing, "stream_writing", fail), patch.object(writing, "update_writing_section") as save:
            events = "".join([s async for s in writing._prose_events(["prompt"], {"id": "sec"})])
            self.assertIn("[ERROR]", events)
            self.assertNotIn("[DONE]", events)
            save.assert_not_awaited()

    async def test_prose_and_handbook_use_codex_and_reset_on_failure(self):
        async def lines():
            yield 'data: {"choices":[{"delta":{"content":"半段"}}]}'
            yield 'data: {"choices":[{"delta":{},"finish_reason":"length"}]}'

        async def gemini():
            yield SimpleNamespace(text="完整", candidates=[SimpleNamespace(finish_reason="STOP")])

        session = MagicMock()
        session.__aenter__.return_value = MagicMock()
        resp = session.__aenter__.return_value.stream.return_value.__aenter__.return_value
        resp.raise_for_status = MagicMock()
        resp.aiter_lines = lines
        with patch.multiple(settings, codex_model="gpt-6.1-sol", codex_api_key="test", codex_base_url="https://example.test"), \
             patch.object(httpx, "AsyncClient", return_value=session), \
             patch.object(writing.client.aio.models, "generate_content_stream", side_effect=lambda **kwargs: gemini()) as fallback:
            for style in (True, False):
                chunks = [s async for s in writing_provider.stream_writing("风格和正文", "规则", style=style)]
                self.assertEqual(chunks, ["半段", None, "完整"])
                body = session.__aenter__.return_value.stream.call_args.kwargs["json"]
                self.assertTrue(body["stream"])
                self.assertEqual(body["model"], "gpt-6.1-sol")
                self.assertEqual(body["reasoning_effort"], "high")
                self.assertEqual(fallback.call_args.kwargs["contents"], "风格和正文")

    async def test_style_comparison_only_uses_style_references(self):
        with patch.object(writing, "_ensure_task_owner"), \
             patch.object(writing, "get_writing_task", return_value={"reference_files": ["史料"]}), \
             patch.object(writing, "get_writing_section", return_value={"content": "该段正文"}), \
             patch.object(writing_samples, "retrieve", return_value="范文措辞"), \
             patch.object(writing, "query_rag_by_files") as factual, \
             patch.object(writing.client.aio.models, "generate_content", return_value=SimpleNamespace(text="总分：82")) as model:
            response = await writing.evaluate_content("t", "s", {"id": 7})
            events = "".join([s async for s in response.body_iterator])
            self.assertIn('"has_style": true', events)
            self.assertIn("范文措辞", model.call_args.kwargs["contents"])
            factual.assert_not_awaited()

    async def test_all_four_prose_entry_points_have_style_and_complete_target(self):
        task = dict(session_id="session", title="隋唐", style_req="克制", style_skills="写作规则",
                    content_req="内容要求", outline="## 正文", word_count=5000)
        saved = "## 正文\n" + "大唐" * 2000 + "正文尾部"
        focus = dict(id="s", task_id="t", updated_at="revision", heading="正文", section_index=2,
                     content=saved, status="draft", sub_outline="章节大纲")
        rows = [dict(id="p", section_index=0, heading="上章", content="作者定稿", status="confirmed"), focus]
        prompts = []

        async def stream(prompt):
            prompts.append(prompt)
            yield "新正文"

        async def chat(prompt, system):
            prompts.append(prompt)
            return "讨论"

        with patch.object(writing, "_ensure_task_owner"), patch.object(writing, "get_writing_task", return_value=task), \
             patch.object(writing, "get_writing_section", return_value=focus), \
             patch.object(writing, "get_writing_sections", return_value=rows), \
             patch.object(writing, "get_writing_content", return_value={"content": saved}), \
             patch.object(writing, "get_context", return_value=[]), patch.object(writing, "save_message"), \
             patch.object(writing, "update_writing_section", return_value=True), \
             patch.object(writing_samples, "retrieve", return_value="范文措辞"), \
             patch.object(writing, "stream_writing", stream), patch.object(writing, "generate_writing_chat_reply", chat):
            user = {"id": 7}
            for response in (await writing.generate_content("t", user), await writing.generate_section_content("t", "s", user)):
                self.assertIn("[DONE]", "".join([s async for s in response.body_iterator]))
            await writing.writing_task_chat("t", "讨论", user)
            await writing.section_chat("t", "s", "讨论", user)
        self.assertEqual(len(prompts), 4)
        for prompt in prompts:
            for part in ("克制", "写作规则", "范文措辞", "作者定稿", saved):
                self.assertIn(part, prompt)
            self.assertEqual(prompt.count(saved), 1)

    async def test_tool_results_cannot_overrun_budget(self):
        call = {"id": "1", "function": {"name": "web_search", "arguments": '{"query":"资料"}'}}
        session = MagicMock()
        post = session.__aenter__.return_value.post
        post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://example.test"),
                                          json={"choices": [{"message": {"tool_calls": [call]}}]})
        with patch.multiple(settings, codex_api_key="x", codex_base_url="https://example.test"), \
             patch.object(httpx, "AsyncClient", return_value=session), \
             patch.object(writing_chat, "fetch_from_web", return_value="文" * limits.PROMPT), \
             patch.object(writing.client.aio.models, "generate_content") as fallback:
            with self.assertRaises(limits.InputLimit):
                await writing_chat.generate_writing_chat_reply("问题", "系统")
            post.assert_awaited_once()
            fallback.assert_not_called()

    async def test_whole_body_checks_chapter_count_and_size(self):
        for article in ("## 章\n" * 21, "## 章\n" + "文" * 12001):
            with self.assertRaises(limits.InputLimit):
                limits.check_body(article, False)

    async def test_stream_chapter_boundary_and_reset(self):
        async def generate(prompt):
            if "第二" in prompt:
                self.assertIn("第一正文", prompt)
                yield "截断"
                yield None
                yield "第二正文"
            else:
                yield "第一正文"
        with patch.object(writing, "stream_writing", generate):
            events = "".join([s async for s in writing._prose_events(["第一", "第二"])])
        self.assertIn("data: [CHAPTER]", events)
        self.assertIn("data: [RESET]", events)
        self.assertTrue(events.endswith("data: [DONE]\n\n"))


@unittest.skipUnless(os.getenv("TSAI_TEST_DATABASE") == "1", "Temporary tables require local pgvector")
class LibrarySqlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        database = Database(settings.database_url, force_rollback=True)
        await database.connect()
        self.addAsyncCleanup(database.disconnect)
        for obj in (db, writing):
            p = patch.object(obj, "database", database)
            p.start()
            self.addCleanup(p.stop)
        await database.execute("""CREATE TEMP TABLE writing_tasks (
            id UUID PRIMARY KEY, user_id INT, style_skills TEXT DEFAULT '旧手册', style_skills_updated_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ, style_req TEXT DEFAULT '', style_source_text TEXT DEFAULT '')""")
        for _, sql in writing_samples.SCHEMA:
            await database.execute(sql.replace("CREATE TABLE", "CREATE TEMP TABLE"))
        self.task = {"id": uuid.uuid4(), "user_id": 17, "style_library_version": 1}
        self.tid = str(self.task["id"])
        self.other = uuid.uuid4()
        await database.execute("INSERT INTO writing_tasks(id,user_id) VALUES (:id,17),(:other,17)",
                               {"id": self.tid, "other": self.other})
        self.user = await database.fetch_one("SELECT 17 AS id, 10 AS max_file_size_mb")

    async def test_ingestion_retrieval_invalidation_and_isolation(self):
        text = "## 开篇\n" + "战场形势发生了变化。" * 1000 + "全文末尾"
        file = UploadFile(filename="范文.md", file=io.BytesIO(text.encode()))
        vector = [1.0] + [0.0] * (settings.embedding_dim - 1)
        with patch.object(writing_samples, "enqueue", return_value=True) as submit:
            await writing.add_sample(self.tid, None, file, self.user)
        sid, job = submit.call_args.args
        with patch.object(writing_samples, "get_embeddings_batch", side_effect=lambda c, xs, **kw: [vector]*len(xs)):
            await writing_samples.index_sample(str(sid), str(job))
        rows = await writing.list_samples(self.tid, self.user)
        self.assertEqual(rows[0]["status"], "ready")
        self.assertEqual(rows[0]["size"], len(text))
        self.assertIn("全文末尾", await writing_samples.distillation_examples(self.task))
        self.assertFalse(await db.update_style_skills(self.tid, "过时", expected_library_version=0))
        with patch.object(writing_samples, "get_embedding", return_value=vector):
            result = await writing_samples.retrieve(self.task, "战场")
            self.assertIn("战场", result)
            self.assertLessEqual(len(result), 4000)
            self.assertFalse(await writing_samples.retrieve(dict(self.task, id=self.other), "战场"))
            self.assertFalse(await writing_samples.retrieve(dict(self.task, user_id=19), "战场"))
            with self.assertRaises(HTTPException):
                await writing.view_sample(str(self.other), sid, self.user)
            await writing.change_sample(self.tid, sid, "disable", self.user)
            self.assertFalse(await writing_samples.retrieve(self.task, "战场"))
            await writing.change_sample(self.tid, sid, "enable", self.user)
            self.assertTrue(await writing_samples.retrieve(self.task, "战场"))
            await writing.change_sample(self.tid, sid, "delete", self.user)
            self.assertFalse(await writing_samples.retrieve(self.task, "战场"))
            self.assertEqual(await db.database.fetch_val("SELECT COUNT(*) FROM writing_style_chunks"), 0)
