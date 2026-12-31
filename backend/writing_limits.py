"""Character budgets for writing requests (including system instructions)."""
import re

from fastapi import HTTPException

SECTION = 12_000
ARTICLE = 24_000
PROMPT = 32_000
CHAPTERS = 20
GENERATION_TOTAL = 120_000
QUERY = 2_000
MESSAGE = 4_000
HISTORY = 4_000


class InputLimit(HTTPException):
    def __init__(self, label, actual, maximum, hint="请精简内容或改用分段编辑", unit="字符"):
        super().__init__(413, f"{label}共 {actual} {unit}，上限 {maximum} {unit}。"
                              f"{hint}。本次超限内容未发送给 AI。")


def check(label, value, maximum=PROMPT, hint="请精简内容或改用分段编辑"):
    if len(value) > maximum:
        raise InputLimit(label, len(value), maximum, hint)
    return value


def check_prompt(prompt, system="", extra=0):
    size = len(prompt) + len(system) + extra
    if size > PROMPT:
        raise InputLimit("本轮输入（含规则、正文及参考资料）", size, PROMPT,
                         "请缩短正文、大纲或要求，减少参考资料，或改用分段编辑")


def check_body(text, sectional):
    if sectional:
        check("当前段落正文", text, SECTION, "请先拆分该段落")
    else:
        check("当前全文", text, ARTICLE, "请改用分段编辑")
        chapters = re.split(r"(?m)(?=^## )", text)[1:]
        check_chapters(len(chapters))
        for i, chapter in enumerate(chapters, 1):
            check(f"全文第 {i} 章", chapter.strip(), SECTION, "请先拆分该章")


def check_chapters(count):
    if count > CHAPTERS:
        raise InputLimit("一次处理的章节", count, CHAPTERS, "请改用分段编辑", "章")


def recent_history(rows):
    lines = []
    remaining = HISTORY
    for row in reversed(rows):
        decision = (row.get("writing_decision") or "")
        line = f"{row['role']}{'（'+decision+'）' if decision else ''}: {row['content']}"
        if len(line) > remaining:
            if remaining >= 120:
                side = (remaining-24)//2
                lines.append(line[:side] + "\n…（历史节选，不能视为授权）…\n" + line[-side:])
            break
        lines.append(line)
        remaining -= len(line)+1
    return "\n".join(reversed(lines))
