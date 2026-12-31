"""Integration checks run against temporary PostgreSQL tables, with fake AI providers."""
import json
import os
import unittest
import uuid
from unittest.mock import patch

from databases import Database
from fastapi import HTTPException

import writing
from backend import db, writing_context as ctx, writing_learning as learning, writing_limits as limits
from backend import writing_previews as previews, writing_style as style, writing_chat
from settings import settings


class ContextTests(unittest.TestCase):
    def test_history_keeps_long_last_reply_and_decision(self):
        history = limits.recent_history([dict(role="assistant", content="开头" + "中" * 5000 + "结尾",
                                             writing_decision="已放弃")])
        self.assertLessEqual(len(history), 4000)
        for word in ("开头", "结尾", "已放弃", "历史节选"):
            self.assertIn(word, history)

    def test_budget_prefers_relevant_evidence_and_never_cuts_core(self):
        for question, first in [("文风如何", "风格"), ("史料来源", "文献"), ("那呢", "最近"), ("跨章重复", "跨章")]:
            extra, receipt = ctx.fit("字"*24000, "规则", [(k,k*2000) for k in ("最近","风格","文献","跨章")],
                                     mode=ctx.intent(question))
            self.assertLessEqual(len(extra)+24002, ctx.TARGET)
            self.assertEqual(receipt["used"][0]["label"], first)
            self.assertTrue(receipt["reduced"])
        with self.assertRaises(limits.InputLimit):
            ctx.fit("字"*32000, "规则", [])

    def test_cross_section_requires_explicit_question(self):
        rows = [dict(id=i, heading=f"章{i}", content=f"独立内容{i}", status="draft") for i in range(130)]
        only = str(ctx.structure(rows, rows[70], "写法自然吗"))
        self.assertNotIn("独立内容", only)
        self.assertIn("第71/130段", only)
        self.assertLess(len(only),1800)
        self.assertIn("独立内容1", str(ctx.structure(rows, rows[70], "和第二章是否重复？")))

    def test_thresholds_use_net_changes(self):
        rows = [dict(id=i, content="甲"*3000) for i in range(3)]
        self.assertFalse(learning.changes(rows[:2], None)[1])
        baseline, due, _ = learning.changes(rows, None)
        self.assertTrue(due)
        for row in rows:
            row["content"] = "**" + row["content"] + "**  \n微调"
        self.assertFalse(learning.changes(rows,baseline)[1])
        rows[0]["content"] = "乙"*1000+"甲"*2000
        self.assertFalse(learning.changes(rows,baseline)[1])
        for r in rows:
            r["content"] = "乙"*1000+"甲"*2000
        self.assertTrue(learning.changes(rows,baseline)[1])
        rows[0]["content"] = "乙"*8000
        self.assertTrue(learning.changes(rows[:1],baseline)[1])
        _, texts = learning.excerpts(rows*10, [])
        self.assertLessEqual(sum(map(len,texts)),12000)


@unittest.skipUnless(os.getenv("TSAI_TEST_DATABASE") == "1", "Temporary PostgreSQL tables")
class LearningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conn = Database(settings.database_url, force_rollback=True)
        await self.conn.connect()
        self.addAsyncCleanup(self.conn.disconnect)
        for module in (db, writing):
            patcher = patch.object(module,"database",self.conn)
            patcher.start()
            self.addCleanup(patcher.stop)
        for sql in [
            "CREATE TEMP TABLE messages(id SERIAL PRIMARY KEY,session_id UUID,role TEXT,content TEXT)",
            """CREATE TEMP TABLE writing_tasks(id UUID PRIMARY KEY,user_id INT,session_id UUID, title TEXT DEFAULT '标题',
               style_req TEXT DEFAULT '简洁',style_skills TEXT DEFAULT '手册', style_skills_updated_at TIMESTAMPTZ,
               style_source_text TEXT,style_library_version INT DEFAULT 0,word_count INT DEFAULT 0,
               content_req TEXT DEFAULT '',outline TEXT DEFAULT '',toc TEXT DEFAULT '',reference_files JSONB DEFAULT '[]',
               outline_updated_at TIMESTAMPTZ,toc_updated_at TIMESTAMPTZ,created_at TIMESTAMPTZ,updated_at TIMESTAMPTZ)""",
            """CREATE TEMP TABLE writing_sections(id UUID PRIMARY KEY,task_id UUID, section_index INT, heading TEXT,
               content TEXT, sub_outline TEXT DEFAULT '', status TEXT DEFAULT 'confirmed',word_count_target INT DEFAULT 0,
               last_generated_at TIMESTAMPTZ, outline_review_baseline TEXT,created_at TIMESTAMPTZ,
               updated_at TIMESTAMPTZ DEFAULT NOW())""",
            previews.PREVIEW_SCHEMA.replace("CREATE TABLE","CREATE TEMP TABLE"),
        ]:
            await self.conn.execute(sql)
        for _ in range(2):
            for _, sql in learning.SCHEMA:
                await self.conn.execute(sql.replace("CREATE TABLE","CREATE TEMP TABLE"))
        self.tid, self.session = str(uuid.uuid4()), str(uuid.uuid4())
        self.ids = [str(uuid.uuid4()) for _ in range(3)]
        self.user = {"id":7}
        await self.conn.execute("INSERT INTO writing_tasks(id,user_id,session_id) VALUES (:tid,7,:sid)",
                                {"tid":self.tid,"sid":self.session})
        for i,sid in enumerate(self.ids):
            await self.conn.execute("""INSERT INTO writing_sections(id,task_id,section_index,heading,content)
                VALUES (:sid,:tid,:i,:heading,:text)""", dict(sid=sid,tid=self.tid,i=i,heading=f"标题{i}",
                    text="开篇用短句交代时间地点。" + str(i)*1200 + "战争经过" + "甲"*1500 + "末尾"))
        self.vector = [1.0]+[0.0]*(settings.embedding_dim-1)

    async def test_scoped_history_and_long_question(self):
        await self.conn.execute("INSERT INTO messages(session_id,role,content) VALUES (:sid,'user','旧版对话')",
                                {"sid":self.session})
        await self.conn.execute("""UPDATE writing_tasks SET reference_files='["史料"]'""")
        await db.save_message(self.session,"user","全文消息", writing_scope="article")
        for marker in ("甲","乙"):
            await db.save_message(self.session,"user",marker, writing_scope=ctx.scope(self.ids[0],marker))
        await db.save_message(self.session,"user","其他章节消息", writing_scope=ctx.scope(self.ids[1]))
        await db.save_message(self.session,"user","当前问题", writing_scope=ctx.scope(self.ids[0]))
        question = "核实" + "字"*3900 + "保留尾部"
        answer = writing_chat.ChatReply("答复","test-model",5000,True)
        with patch.object(writing,"get_embedding",return_value=self.vector) as embed, \
             patch.object(writing,"query_rag_by_files",return_value=[{"content":"正文资料","source_file":"史料"}]), \
             patch.object(writing,"generate_writing_chat_reply",return_value=answer) as chat:
            await writing.section_chat(self.tid,self.ids[0],question,self.user)
        self.assertLessEqual(len(embed.await_args.args[1]),limits.QUERY)
        prompt = chat.await_args.args[0]
        for t in (question, "当前问题", "正文资料", "全篇目录"):
            self.assertIn(t,prompt)
        for t in ("旧版对话","其他章节消息","全文消息"):
            self.assertNotIn(t,prompt)
        history = await writing.writing_history(self.tid,writing.HistoryRequest(section_id=self.ids[0]),self.user)
        self.assertEqual(len(history),3)
        self.assertTrue(history[-1]["writing_reference"]["fallback"])
        for req, expected in [(writing.HistoryRequest(legacy=True),"旧版对话"),
                              (writing.HistoryRequest(),"全文消息"),
                              (writing.HistoryRequest(section_id=self.ids[0],marker="甲"),"甲")]:
            result = await writing.writing_history(self.tid,req,self.user)
            self.assertEqual([r["content"] for r in result],[expected])

    async def test_confirmed_writers_archived_and_stale_requests(self):
        tid,sid = self.tid,self.ids[0]
        for status in ("confirmed","archived"):
            await self.conn.execute("UPDATE writing_sections SET status=:s", {"s":status})
            for method in (writing.generate_section_content,writing.format_section_content):
                with self.assertRaises(HTTPException) as error:
                    await method(tid,sid,self.user)
                self.assertEqual(error.exception.status_code,409)
            self.assertFalse(await db.update_writing_section(sid,tid,status="draft",content="错写"))
        await self.conn.execute("UPDATE writing_sections SET status='draft'")
        row = await db.get_writing_section(sid,tid)
        async def confirm_during_format(*args):
            await db.update_writing_section(sid,tid,status="confirmed")
            return "过期的排版"
        with patch.object(writing.asyncio,"to_thread",side_effect=confirm_during_format):
            with self.assertRaises(HTTPException):
                await writing.format_section_content(tid,sid,self.user)
        await db.update_writing_section(sid,tid,status="draft")
        with self.assertRaises(HTTPException):
            await writing.patch_section(tid,sid,writing.UpdateSectionRequest(content="旧窗口",expected_revision=row["updated_at"]), self.user)
        self.assertEqual(row["content"],(await db.get_writing_section(sid,tid))["content"])

    async def test_preview_decision_persists_in_correct_scope(self):
        sid = self.ids[0]
        await db.update_writing_section(sid,self.tid,status="draft")
        for accept in (False,True):
            with patch.object(writing,"generate_writing_chat_reply",return_value="[SECTION_UPDATE_START]新正文[SECTION_UPDATE_END]"):
                result = await writing.section_chat(self.tid,sid,"修改",self.user)
            await previews.decide(self.tid,sid,uuid.UUID(result["preview"]["id"]),accept,"新正文")
            rows = await db.get_context(self.session,writing_scope=ctx.scope(sid))
            self.assertEqual(rows[-1]["writing_decision"],"已采纳" if accept else "已放弃")
        self.assertEqual((await db.get_writing_section(sid,self.tid))["status"],"draft")

    async def test_index_candidates_review_and_rollback(self):
        async def extract(prompt,system,style):
            self.assertLessEqual(len(prompt+system),20000)
            yield json.dumps([dict(source=1,quote="开篇用短句交代时间地点。",rule="开篇交代时间"),
                              dict(source=2,quote="开篇用短句交代时间地点。",rule="多用短句"),
                              dict(source=1,quote="不是样本中的文字不能当作依据",rule="无效规则")])
        with patch("backend.tasks.learn_writing.apply_async") as send, \
             patch.object(learning.samples,"get_embeddings_batch",side_effect=lambda c,xs,**kw:[self.vector]*len(xs)), \
             patch.object(learning,"stream_writing",extract):
            self.assertTrue(await learning.enqueue(self.tid))
            self.assertFalse(await learning.enqueue(self.tid))
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.kwargs["queue"],"tsai")
            await learning.run(*send.call_args.kwargs["args"])
        info = await learning.view(self.tid)
        self.assertEqual(info["status"],"ready")
        self.assertTrue(all(r["ready"] for r in info["sections"]))
        self.assertEqual(len(info["candidate"]["rules"]),2)
        self.assertNotIn("开篇交代时间",style.requirements(await db.get_writing_task(self.tid,7)))
        await learning.review(self.tid,"accept",info["candidate"]["id"],[0])
        active = (await learning.view(self.tid))["versions"][0]
        task = await db.get_writing_task(self.tid,7)
        self.assertIn("开篇交代时间",style.requirements(task))
        self.assertNotIn("多用短句",style.requirements(task))
        self.assertEqual(task["style_skills"],"手册")
        await learning.review(self.tid,"clear","",[])
        self.assertFalse((await db.get_writing_task(self.tid,7))["author_habits"])
        await learning.review(self.tid,"rollback",active["id"],[])
        self.assertEqual((await db.get_writing_task(self.tid,7))["author_habits"],"开篇交代时间")
        for _ in range(12):
            await learning.review(self.tid,"clear","",[])
        self.assertEqual(len((await learning.view(self.tid))["versions"]),10)

    async def test_incremental_index_unconfirmation_and_isolation(self):
        row = (await learning.sources(self.tid))[0]
        sid = row["id"]
        task = await db.get_writing_task(self.tid,7)
        with patch.object(learning.samples,"get_embeddings_batch",side_effect=lambda c,xs,**kw:[self.vector]*len(xs)) as batch, \
             patch.object(learning.samples,"get_embedding",return_value=self.vector):
            await learning.index_section(row)
            initial_count = len(batch.await_args.args[1])
            row = (await learning.sources(self.tid))[0]
            hits = await learning.retrieve(task,[row],"战争")
            self.assertIn("战争经过",hits[0]["content"])
            self.assertFalse(await learning.retrieve(dict(task,user_id=8),[row],"战争"))
            await db.update_writing_section(sid,self.tid,status="draft")
            self.assertFalse(await learning.retrieve(task,[row],"战争"))
            await db.update_writing_section(sid,self.tid,status="confirmed")
            self.assertTrue((await learning.sources(self.tid))[0]["style_ready"])
            await learning.index_section(row)
            self.assertEqual(batch.await_count,1)
            await db.update_writing_section(sid,self.tid,status="draft")
            await db.update_writing_section(sid,self.tid,content=row["content"]+"新结尾")
            await db.update_writing_section(sid,self.tid,status="confirmed")
            self.assertFalse(await learning.retrieve(task,[row],"战争"))
            await learning.index_section((await learning.sources(self.tid))[0])
            self.assertLess(len(batch.await_args.args[1]),initial_count)
            await writing.change_learning(self.tid,writing.LearningAction(action="disable",target=str(sid)),self.user)
            self.assertFalse(await learning.retrieve(task,[row],"战争"))

    async def test_new_confirmation_invalidates_old_job_and_evidence(self):
        async def extract(prompt, system, style):
            yield json.dumps([dict(source=1,quote="开篇用短句交代时间地点。",rule="短句开篇")])
        with patch("backend.tasks.learn_writing.apply_async") as submit, \
             patch.object(learning.samples, "get_embeddings_batch", side_effect=lambda c,xs,**kw:[self.vector]*len(xs)), \
             patch.object(learning,"stream_writing",extract):
            await learning.enqueue(self.tid)
            old = submit.call_args.kwargs["args"]
            await db.update_writing_section(self.ids[0], self.tid, status="draft")
            await learning.enqueue(self.tid, manual=True)
            await learning.run(*old)
            self.assertEqual((await learning.view(self.tid))["status"], "pending")
            await learning.run(*submit.call_args.kwargs["args"])
            candidate = (await learning.view(self.tid))["candidate"]
        await db.update_writing_section(self.ids[1], self.tid, status="draft")
        self.assertIsNone((await learning.view(self.tid))["candidate"])
        with self.assertRaises(HTTPException) as err:
            await learning.review(self.tid, "accept", candidate["id"], [0])
        self.assertEqual(err.exception.status_code, 409)
        self.assertFalse((await db.get_writing_task(self.tid, 7))["author_habits"])

    async def test_full_saved_target_survives_optional_context_pressure(self):
        text = "开头" + "文" * 11980 + "这部分在正文末尾。"
        sid = self.ids[1]
        await self.conn.execute("UPDATE writing_sections SET content=:body", {"body":text})
        await self.conn.execute("UPDATE writing_tasks SET content_req=:req", {"req":"要"*11500})
        question = "当前这一段如何收尾？"
        with patch.object(writing,"generate_writing_chat_reply", return_value="建议") as chat, \
             patch.object(learning.samples,"retrieve",return_value="范文"*1900):
            reply = await writing.section_chat(self.tid, sid, question, self.user)
        prompt, system = chat.await_args.args
        self.assertIn(text, prompt)
        self.assertIn("要"*11500, prompt)
        self.assertIn(question, prompt)
        self.assertLessEqual(len(prompt)+len(system),limits.PROMPT)
        self.assertTrue(reply["reference"]["reduced"])

    async def test_quality_evaluation_reads_saved_end(self):
        from types import SimpleNamespace
        text = "文" * 11980 + "这是最后一个句子"
        await self.conn.execute("UPDATE writing_sections SET content=:body", {"body":text})
        with patch.object(writing.client.aio.models,"generate_content",return_value=SimpleNamespace(text="评分：90")) as model:
            response = await writing.evaluate_content(self.tid, self.ids[0], self.user)
            _ = [chunk async for chunk in response.body_iterator]
        self.assertEqual(model.await_count,2)
        for call in model.await_args_list:
            self.assertIn(text,call.kwargs["contents"])
            self.assertLessEqual(len(call.kwargs["contents"]),limits.PROMPT)
