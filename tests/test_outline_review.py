from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import writing
from backend.outline_review import markdown_headings, outline_review_reason, valid_local_outline


HEADINGS = ("关陇集团的形成", "隋朝的倏兴倏灭与隋末遗产", "晋阳起兵到武德定鼎")
CONTENT = "## 龙兴关陇\n\n" + "\n\n".join(
    "### " + title + "\n\n" + ("这里是作者已经保存的具体历史内容，不应被模型重新分组。" * 50)
    for title in HEADINGS
)
OUTLINE = "\n\n".join("### " + title + "\n- 按实际正文概括。" for title in HEADINGS)


class ReviewGateTests(unittest.TestCase):
    def test_identical_and_formatting_only_edits_skip(self):
        self.assertIsNone(outline_review_reason(CONTENT, CONTENT))
        self.assertIsNone(outline_review_reason(CONTENT, CONTENT.replace("具体历史内容", "**具体历史内容**")))
        self.assertIsNone(outline_review_reason(None, CONTENT))
        self.assertIsNone(outline_review_reason("", CONTENT))

    def test_five_character_edit_and_small_detail_expansion_skip(self):
        self.assertIsNone(outline_review_reason(CONTENT, CONTENT.replace("具体历史内容", "历史相关细节", 1)))
        self.assertIsNone(outline_review_reason(CONTENT, CONTENT + "补充细节。" * 30))

    def test_structural_edit_and_large_rewrite_qualify(self):
        self.assertIsNotNone(outline_review_reason(CONTENT, CONTENT + "\n### 新增的研究视角\n另一主题"))
        self.assertIsNotNone(outline_review_reason(CONTENT, CONTENT.replace(HEADINGS[0], "完全不同的主题")))
        self.assertIsNotNone(outline_review_reason("## 章\n" + "甲" * 2000, "## 章\n" + "乙" * 2000))

    @unittest.skipUnless(Path("docs/old_edit.md").exists() and Path("docs/new_edit.md").exists(), "user reproduction files are local-only")
    def test_user_supplied_edits_do_not_trigger_review(self):
        old, new = (Path("docs", name).read_text() for name in ("old_edit.md", "new_edit.md"))
        self.assertEqual(markdown_headings(old), markdown_headings(new))
        self.assertIsNone(outline_review_reason(old, new))
        self.assertGreater(new.index("### 晋阳起兵到武德定鼎"), 3000)

    def test_wrong_missing_or_renamed_subheadings_are_rejected(self):
        self.assertTrue(valid_local_outline(OUTLINE, CONTENT))
        self.assertFalse(valid_local_outline("* **关陇集团的起源与结构**：宇文泰与八柱国体系。", CONTENT))
        self.assertFalse(valid_local_outline(OUTLINE.replace("### " + HEADINGS[2], "### 帝国工程与崩塌逻辑"), CONTENT))
        self.assertFalse(valid_local_outline(OUTLINE.split("### " + HEADINGS[2])[0], CONTENT))
        self.assertFalse(valid_local_outline("## 错误章节\n" + OUTLINE, CONTENT))
        self.assertFalse(valid_local_outline("无", "无小标题的正文"))

    def test_code_fences_are_not_real_headings(self):
        self.assertEqual(markdown_headings("### 正文\n```markdown\n### 代码\n```"), [(3, "正文")])


class ReviewModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_receives_the_entire_tail_and_validated_local_outline(self):
        quote = "这里是作者已经保存的具体历史内容，不应被模型重新分组。"
        reply = "需要调整：是\n调整原因：新增章节使旧细纲不完整\n依据原文：" + quote + "\n本段大纲建议：\n" + OUTLINE
        with patch.object(writing.client.aio.models, "generate_content", new_callable=AsyncMock,
                          return_value=SimpleNamespace(text=reply)) as model:
            review = await writing._check_outline_drift(
                {"title": "测试"}, [{"id": "section", "sub_outline": "旧细纲"}],
                "section", "龙兴关陇", CONTENT, previous_content="旧正文",
            )
        prompt = model.call_args.kwargs["contents"]
        self.assertIn(CONTENT, prompt)
        self.assertIn("### " + HEADINGS[2], prompt)
        self.assertEqual(review["section_suggestion"], OUTLINE)
        self.assertIsNone(review["overall_suggestion"])
        self.assertEqual(review["retrofits"], [])
        self.assertEqual(review["review_content_hash"], writing._review_hash(CONTENT))

    async def test_bad_subheadings_or_fake_evidence_never_reach_dialog(self):
        for evidence, outline in [("这里是作者已经保存的具体历史内容，不应被模型重新分组。", "* 隋朝帝国工程"),
                                  ("这是一段正文中从来不存在的虚构依据引用。", OUTLINE)]:
            reply = f"需要调整：是\n调整原因：变更\n依据原文：{evidence}\n本段大纲建议：\n{outline}"
            with patch.object(writing.client.aio.models, "generate_content", new_callable=AsyncMock,
                              return_value=SimpleNamespace(text=reply)):
                self.assertIsNone(await writing._check_outline_drift(
                    {}, [{"id": "section"}], "section", "标题", CONTENT,
                ))


if __name__ == "__main__":
    unittest.main()
