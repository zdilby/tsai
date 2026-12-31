"""One-use approvals for writing chat. Store only revision and content digests."""
import hashlib
import re
import uuid

from fastapi import HTTPException
from backend import db

PREVIEW_SCHEMA = """
    CREATE TABLE IF NOT EXISTS writing_chat_previews (
        task_id UUID NOT NULL REFERENCES writing_tasks(id) ON DELETE CASCADE,
        target TEXT NOT NULL,
        id UUID NOT NULL DEFAULT gen_random_uuid(),
        revision TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (task_id, target)
    )
"""

_MARKER = re.compile(r"\[(?:WRITING|SECTION)_UPDATE_(?:START|END)\]")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _revision(row, sectional):
    row = row or {}
    version = (row.get("updated_at"), row.get("status")) if sectional else row.get("version", 0)
    return _digest(f"{version}\n{row.get('content') or ''}")


def _target(section_id):
    return "section/" + str(section_id) if section_id is not None else "article"


async def preview_reply(task_id, section_id, original, answer):
    """A marker is only a proposal, never authorization. Don't echo raw markers to old clients."""
    markers = _MARKER.findall(answer)
    if not markers:
        return {"answer": answer}
    sectional = section_id is not None
    scope = "SECTION" if sectional else "WRITING"
    start, end = f"[{scope}_UPDATE_START]", f"[{scope}_UPDATE_END]"
    if markers != [start, end]:
        return {"answer": "修改建议不完整或目标不一致，正文未变动。请重新提出修改要求。"}
    before, _, rest = answer.partition(start)
    candidate, _, after = rest.partition(end)
    candidate = candidate.strip()
    original = original or {}
    saved = original.get("content") or ""
    if not candidate or candidate == saved.strip():
        return {"answer": "没有可替换的新内容，正文未变动。"}
    if sectional and original.get("status") in ("confirmed", "archived"):
        return {"answer": "该段落已确认或归档，正文未变动。请先恢复为可编辑状态，再请求修改。"}

    row = await db.database.fetch_one("""
        INSERT INTO writing_chat_previews(task_id, target, revision, content_hash, expires_at)
        VALUES (:tid, :target, :rev, :digest, NOW() + INTERVAL '30 minutes')
        ON CONFLICT (task_id, target) DO UPDATE SET
            id=EXCLUDED.id, revision=EXCLUDED.revision, content_hash=EXCLUDED.content_hash,
            expires_at=EXCLUDED.expires_at
        RETURNING id
    """, {"tid": task_id, "target": _target(section_id), "rev": _revision(original, sectional),
          "digest": _digest(candidate)})
    explanation = after.strip() or before.strip()
    label = "本段" if sectional else "全文"
    return {
        "answer": f"{label}修改建议" + ("\n\n" + explanation if explanation else ""),
        "preview": {"id": str(row["id"]), "section_id": section_id,
                    "original": saved, "content": candidate},
    }


async def decide(task_id: str, section_id: str | None, preview_id: uuid.UUID, confirmed: bool, content: str):
    """Consume the approval and save through the regular author-edit writers in one transaction."""
    async with db.database.transaction():
        pending = await db.database.fetch_one("""
            DELETE FROM writing_chat_previews
            WHERE task_id=:tid AND target=:target AND id=:pid AND expires_at > NOW()
            RETURNING revision, content_hash
        """, {"tid": task_id, "target": _target(section_id), "pid": preview_id})
        if pending:
            await db.database.execute("""UPDATE messages SET writing_decision=:decision
                WHERE writing_preview=:pid""",
                {"decision":"已采纳" if confirmed else "已放弃", "pid":preview_id})
        if not confirmed:
            return {"saved": False}
        if not pending or not content.strip() or pending["content_hash"] != _digest(content):
            raise HTTPException(409, "预览已失效或内容不一致，请重新请求修改。")
        if section_id is None:
            await db.lock_writing_task(task_id)
            current = await db.get_writing_content(task_id)
        else:
            current = await db.database.fetch_one("""SELECT content, status, updated_at FROM writing_sections
                WHERE task_id=:tid AND id=:sid FOR UPDATE""", {"tid": task_id, "sid": section_id})
            if not current or current["status"] in ("confirmed", "archived"):
                raise HTTPException(409, "段落已确认、归档或删除，无法替换。")
            current = dict(current)
        if pending["revision"] != _revision(current, section_id is not None):
            raise HTTPException(409, "原文或状态已变化，请刷新后重新请求修改。")
        if section_id is None:
            version = await db.save_writing_content(task_id, content)
            return {"saved": True, "version": version}
        if not await db.update_writing_section(section_id, task_id, content=content):
            raise HTTPException(409, "段落已发生变化，请刷新后重试。")
        return {"saved": True}
