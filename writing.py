import asyncio
import hashlib
import json
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from google.genai import types as gtypes
from pydantic import BaseModel

from settings import client, embed_client, settings, logger
from account import get_current_user
from backend.db import (
    database,
    update_session_instruction,
    save_message,
    get_context,
    create_writing_task,
    get_writing_tasks,
    get_writing_task,
    writing_task_owned_by,
    update_writing_task,
    delete_writing_task,
    get_writing_content,
    save_writing_content,
    get_user_processed_files,
    get_writing_sections,
    get_writing_section,
    reconcile_writing_sections,
    sync_task_derived_texts,
    touch_section_generated_at,
    update_writing_section,
    section_heading_from_content,
    record_outline_review_baseline,
    delete_writing_section,
    get_writing_section_images,
    upsert_writing_section_image_prompt,
    upsert_writing_section_image_file,
    update_style_skills,
    save_writing_evaluation,
    get_latest_evaluation,
)
from backend.rag import get_embedding, query_rag_by_files
from backend.writing_chat import generate_writing_chat_reply
from backend.outline_review import markdown_headings, outline_review_reason, valid_local_outline

_FORMAT_SYSTEM = (
    "你是一个专业的中文文章 Markdown 排版助手。\n"
    "任务：将输入文本转换为规范的 Markdown 格式，严格遵守：\n"
    "1. 段落之间必须有空行（两个换行符）\n"
    "2. 章节标题（## 或 ###）必须独占一行，前后各有一个空行\n"
    "3. 完整保留原文所有文字，不增删任何内容\n"
    "4. 超过 150 字的长段落按叙事逻辑适当分段\n"
    "5. 直接输出排版后的 Markdown，不加任何说明或注释"
)
_FORMAT_CHUNK_SIZE = 2200


def _writing_style_context(task: dict) -> str:
    """Use the same current requirement and derived rules for writing and chat."""
    requirement = (task.get("style_req") or "").strip()
    handbook = (task.get("style_skills") or "").strip()
    parts = []
    if requirement:
        parts.append(f"【当前风格要求（以此为准）】\n{requirement}")
    if handbook:
        parts.append(f"【风格技能手册（细化当前要求，不得覆盖或违背当前要求）】\n{handbook}")
    return "\n" + "\n\n".join(parts) + "\n" if parts else ""


def _split_for_format(text: str) -> list[str]:
    """Split text into chunks suitable for one Codex formatting call each."""
    # Prefer splitting at ## section boundaries
    raw = re.split(r'(?=^## )', text, flags=re.MULTILINE)
    chunks: list[str] = []
    for seg in raw:
        seg = seg.strip()
        if not seg:
            continue
        if len(seg) <= _FORMAT_CHUNK_SIZE:
            chunks.append(seg)
            continue
        # Sub-chunk: break at sentence ends near the size limit
        start = 0
        while start < len(seg):
            end = min(start + _FORMAT_CHUNK_SIZE, len(seg))
            if end < len(seg):
                for i in range(end, max(start + _FORMAT_CHUNK_SIZE // 2, start), -1):
                    if seg[i] in '。？！…\n':
                        end = i + 1
                        break
            chunks.append(seg[start:end].strip())
            start = end
    return chunks or [text]


def _codex_format_sync(chunk: str) -> str:
    """Call Codex OpenAI-compatible endpoint synchronously. Raises if not configured."""
    import os
    api_key = os.getenv("CODEX_API_KEY", "").strip()
    base_url = os.getenv("CODEX_BASE_URL", "").strip()
    model = os.getenv("CODEX_MODEL", "gpt-4o").strip()
    if not api_key or not base_url:
        raise RuntimeError("CODEX not configured")
    url = base_url.rstrip("/") + "/chat/completions"
    with httpx.Client(timeout=60) as hc:
        resp = hc.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": _FORMAT_SYSTEM},
                    {"role": "user", "content": chunk},
                ],
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


def _gemini_format_sync(chunk: str) -> str:
    """Format via project Gemini client synchronously."""
    resp = client.models.generate_content(
        model=settings.generation_model,
        contents=chunk,
        config=gtypes.GenerateContentConfig(
            system_instruction=_FORMAT_SYSTEM,
            max_output_tokens=8192,
        ),
    )
    return resp.text


def _format_markdown_sync(raw: str) -> str:
    """Format each chunk: Codex first, fall back to Gemini, preserve on double failure."""
    chunks = _split_for_format(raw)
    results: list[str] = []
    for chunk in chunks:
        if len(chunk.strip()) < 30:
            results.append(chunk)
            continue
        try:
            results.append(_codex_format_sync(chunk).strip())
        except Exception as codex_exc:
            logger.warning("Codex 排版失败，回退 Gemini: %s", codex_exc)
            try:
                results.append(_gemini_format_sync(chunk).strip())
            except Exception as gemini_exc:
                logger.warning("Gemini 排版也失败，保留原文: %s", gemini_exc)
                results.append(chunk)
    return "\n\n".join(results)


def _chat_system_instruction(scope_label: str, start_mark: str, end_mark: str, content_note: str = "") -> str:
    """Build the discuss-first / confirm-before-editing system prompt shared by full-text and section chat.

    The model must never edit on the same turn it detects an edit request — it has to propose
    the change and wait for an explicit "yes" on a later turn (checked against chat history),
    otherwise every casual remark risked being read as an authorization to rewrite the content.
    """
    return (
        f"你是一个专业的写作助手，与用户讨论当前{scope_label}内容。\n"
        "规则：\n"
        f"1.【默认只讨论，不修改】你的职责是回答问题、讨论{scope_label}内容、给建议，"
        "包括与写作任务无关的一般性问题（常识、历史、时效性信息等，包括需要联网搜索确认的问题）——"
        "这些都应直接正常回答，不要联想到修改内容，也不要输出任何修改标记。\n"
        f"2.【提出修改需先征询同意】只有当用户在最新消息中明确希望你修改/改进/调整{scope_label}内容时，"
        "你才可以考虑修改，但本轮**不能**直接输出修改后的内容——而是用一句话说明你打算如何修改，"
        "并反问用户确认，例如：“是否需要我将……修改为……，帮你修改该处内容？”，之后等待用户回复，本轮不要输出任何标记。\n"
        "3.【获得同意后才可执行】只有当结合对话历史判断，你在上一轮已经提出过具体的修改方案并询问确认，"
        "且用户在当前这轮消息中明确表示同意（如“好的”“可以”“是的”“请改”“同意”“确认”等肯定回复）时，"
        "才可以在本轮回复末尾输出以下标记，附上完整修改后的内容（Markdown 格式），"
        "标记之后另起一行用 1-2 句话说明改动要点：\n"
        f"{start_mark}\n"
        f"（完整的修改后{scope_label}内容，保留原有结构，仅修改已获同意的部分，字数不得少于原文{content_note}）\n"
        f"{end_mark}\n"
        "改动说明...\n"
        "4. 除第 3 条情形外，任何时候都不要输出修改标记——哪怕用户的话听起来很像是要求修改，也要先走第 2 条的征询流程。\n"
        f"5. 执行修改时，务必保持整体字数规模，不可随意删减段落。"
    )


def _extract_chat_display(answer: str, start_mark: str, end_mark: str, fallback: str) -> str:
    """Strip the update-markers block from a chat reply, returning only the human-readable part.

    Mirrors the parsing the frontend does to render the assistant bubble, so the persisted
    chat history (for reload) matches what was actually shown live rather than raw markers.
    """
    start_idx = answer.find(start_mark)
    end_idx = answer.find(end_mark)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        explanation = answer[end_idx + len(end_mark):].strip()
        return explanation or fallback
    return answer


def _sse_chunk(text: str) -> str:
    """Format a streamed text chunk as an SSE 'data:' frame.

    JSON-encodes the chunk so an embedded newline (common mid-sentence when
    Gemini streams multi-line markdown) can't be mistaken for the blank line
    that ends an SSE frame — the naive f"data: {text}\\n\\n" form silently
    drops everything after the first embedded newline once the frontend's
    line-based parser only recognizes lines starting with "data: ".
    """
    return f"data: {json.dumps(text, ensure_ascii=False)}\n\n"


writing_router = APIRouter()


def _parse_outline_sections(outline: str) -> list[tuple[str, str]]:
    """Split outline by ## headings → [(heading_line, sub_content), ...]."""
    sections: list[tuple[str, str]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    for line in outline.splitlines():
        if line.startswith("## "):
            if current_heading is not None:
                sections.append((current_heading, "\n".join(current_lines).strip()))
            current_heading = line
            current_lines = []
        elif current_heading is not None:
            current_lines.append(line)
    if current_heading is not None:
        sections.append((current_heading, "\n".join(current_lines).strip()))
    return sections


def _parse_toc(toc: str) -> list[str]:
    """Extract plain heading text from a TOC string.

    Supports '## Heading', '1. Heading', '- Heading' formats.
    Returns a list of plain heading strings (no prefix).
    """
    headings = []
    for line in toc.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("## "):
            headings.append(line[3:].strip())
        elif re.match(r'^\d+[.、)]\s+', line):
            headings.append(re.sub(r'^\d+[.、)]\s+', '', line).strip())
        elif re.match(r'^[-*]\s+', line):
            headings.append(re.sub(r'^[-*]\s+', '', line).strip())
    return [h for h in headings if h]


_templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))


async def require_write_access(request: Request, user: dict = Depends(get_current_user)) -> dict:
    if user["is_admin"]:
        return user
    if not user["can_write"]:
        endpoint_name = getattr(request.scope.get("endpoint"), "__name__", "")
        if (
            endpoint_name in {"writing_page", "writing_task_page"}
            and "text/html" in request.headers.get("accept", "")
        ):
            return RedirectResponse(url="/", status_code=302)
        raise HTTPException(status_code=403, detail="无写作权限")
    return user


@writing_router.get("/", response_class=HTMLResponse)
async def writing_page(request: Request, user: dict = Depends(require_write_access)):
    if isinstance(user, RedirectResponse):
        return user
    tasks = await get_writing_tasks(user["id"])
    if tasks:
        latest_task_id = tasks[0]["id"]
        return RedirectResponse(url=f"/writing/{latest_task_id}")
    return _templates.TemplateResponse(
        "writing.html",
        {
            "request": request, "task_id": None, "task": None, "user": user["username"],
            "can_write": bool(user["can_write"] or user["is_admin"]),
            "can_draw": bool(user["can_draw"] or user["is_admin"]),
            "can_map": bool(user["can_map"] or user["is_admin"]),
        },
    )


class CreateWritingTaskRequest(BaseModel):
    title: str = "未命名写作"
    word_count: int = 0
    style_req: str = ""
    content_req: str = ""


class UpdateWritingTaskRequest(BaseModel):
    title: Optional[str] = None
    word_count: Optional[int] = None
    style_req: Optional[str] = None
    content_req: Optional[str] = None
    outline: Optional[str] = None
    toc: Optional[str] = None
    reference_files: Optional[list[str]] = None
    confirm_reconcile: bool = False


class SaveWritingContentRequest(BaseModel):
    content: str


class UpdateSectionRequest(BaseModel):
    heading: Optional[str] = None
    sub_outline: Optional[str] = None
    content: Optional[str] = None
    word_count_target: Optional[int] = None
    status: Optional[str] = None


class ApplyOutlineReviewRequest(BaseModel):
    review_content_hash: Optional[str] = None
    review_sub_outline_hash: Optional[str] = None
    scope: str   # "section" | "overall"
    section_suggestion: Optional[str] = None
    overall_suggestion: Optional[str] = None
    retrofits: list[dict] = []
    confirm_reconcile: bool = False   # 仅 scope="overall" 触发 >3 高风险确认时，前端二次提交用


class GenerateImagePromptRequest(BaseModel):
    marker_text: str


class SaveImagePromptRequest(BaseModel):
    marker_text: str
    prompt: str


def _serialize_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _serialize_row(row: dict) -> dict:
    return {k: _serialize_value(v) for k, v in row.items()}


async def _ensure_task_owner(task_id: str, user_id: int):
    if not await writing_task_owned_by(task_id, user_id):
        raise HTTPException(status_code=403, detail="无权访问该写作任务")


@writing_router.post("/tasks")
async def create_task(payload: CreateWritingTaskRequest, user: dict = Depends(require_write_access)):
    title = payload.title or "未命名写作"
    task_id, session_id = await create_writing_task(
        user["id"],
        title,
        payload.word_count,
        payload.style_req,
        payload.content_req,
    )
    return {"id": task_id, "title": title, "session_id": session_id}


@writing_router.get("/tasks")
async def list_tasks(user: dict = Depends(require_write_access)):
    tasks = await get_writing_tasks(user["id"])
    return [_serialize_row(t) for t in tasks]


@writing_router.get("/tasks/{task_id}")
async def get_task(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    return _serialize_row(task)


@writing_router.patch("/tasks/{task_id}")
async def patch_task(task_id: str, payload: UpdateWritingTaskRequest, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    data = payload.dict(exclude_none=True, exclude={"confirm_reconcile"})

    # 目录/大纲不再直接落库原始文本——writing_sections 才是权威源，两个字段都是
    # 从它派生、reconcile 结束后重新拼接写回的产物（sync_task_derived_texts）。
    # outline 信息量更全（同时带着每段的 sub_outline），如果这次请求里两个字段都
    # 出现（比如"保存设置"一次性提交了都改过的目录和大纲），以 outline 为准，
    # toc 原始文本不再单独处理。
    reconcile_result = None
    data.pop("outline", None)
    data.pop("toc", None)
    if payload.outline is not None:
        parsed = _parse_outline_sections(payload.outline)
        if parsed:
            new_headings = [h[3:].strip() if h.startswith("## ") else h.strip() for h, _ in parsed]
            new_sub_outlines = [body for _, body in parsed]
            reconcile_result = await reconcile_writing_sections(
                task_id, new_headings, new_sub_outlines, confirm=payload.confirm_reconcile,
            )
        else:
            # 引导阶段：还没有可解析的 "## " 标题结构（用户在写没分章节的草稿），
            # 原样存文本，不触发 sections 同步，避免把随手写的笔记当成"清空所有章节"。
            data["outline"] = payload.outline
    if reconcile_result is None and payload.toc is not None:
        headings = _parse_toc(payload.toc)
        if headings:
            reconcile_result = await reconcile_writing_sections(
                task_id, headings, None, confirm=payload.confirm_reconcile,
            )
        else:
            data["toc"] = payload.toc

    if reconcile_result is not None and reconcile_result["needs_confirm"]:
        style_result = await _save_task_settings(task_id, user["id"], data) if data else None
        return {"success": False, "needs_confirm": True, "reconcile_preview": reconcile_result,
                "style_distillation": style_result}

    style_result = None
    if data:
        style_result = await _save_task_settings(task_id, user["id"], data)

    resp = {"success": True, "style_distillation": style_result}
    if reconcile_result is not None:
        resp["reconcile"] = reconcile_result
    return resp


@writing_router.delete("/tasks/{task_id}")
async def remove_task(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    await delete_writing_task(task_id, user["id"])
    return {"success": True}


@writing_router.get("/tasks/{task_id}/content")
async def get_task_content(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    content = await get_writing_content(task_id)
    if not content:
        return {"content": "", "version": 0}
    return {"content": content["content"], "version": content["version"]}


@writing_router.post("/tasks/{task_id}/content")
async def save_task_content(task_id: str, payload: SaveWritingContentRequest, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    version = await save_writing_content(task_id, payload.content)
    return {"version": version}


@writing_router.get("/files")
async def list_files(user: dict = Depends(require_write_access)):
    files = await get_user_processed_files(user["id"])
    return {"files": files}


@writing_router.post("/generate_style")
async def generate_style(
    url: str = Form(None),
    file: UploadFile = File(None),
    task_id: str = Form(None),
    user: dict = Depends(require_write_access),
):
    if not url and (not file or not file.filename):
        raise HTTPException(status_code=422, detail="请提供 URL 或上传文档")

    if url:
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as hc:
                resp = await hc.get(url, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
                html = resp.text
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"URL 获取失败：{e}")
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\s+", " ", text).strip()
    else:
        import os
        from midware.tools import parse_text_from_bytes
        data = await file.read()
        suffix = os.path.splitext(file.filename)[1].lower()
        try:
            chunks = parse_text_from_bytes(data, suffix)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"文件解析失败：{e}")
        text = " ".join(chunks)

    text = text[:6000]
    if not text.strip():
        raise HTTPException(status_code=400, detail="未能提取到有效文本内容")

    # Save source text for later style distillation / comparison
    if task_id and await writing_task_owned_by(task_id, user["id"]):
        await update_writing_task(task_id, user["id"], style_source_text=text)

    prompt = (
        "请分析以下文本的写作风格，输出 2-4 句话的风格描述，"
        "涵盖：行文语气（正式/口语/学术等）、用词特点、句式习惯、叙述节奏等，"
        "仅输出风格描述，不引用原文，不加任何额外说明。\n\n"
        f"文本内容：\n{text}"
    )

    async def generator():
        try:
            stream = await client.aio.models.generate_content_stream(
                model=settings.generation_model, contents=prompt
            )
            async for chunk in stream:
                if chunk.text:
                    yield _sse_chunk(chunk.text)
        except Exception as e:
            logger.exception("风格生成失败: %s", e)
            yield f"data: 生成失败：{e}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.get("/tasks/{task_id}/generate_outline")
async def generate_outline(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    prompt = (
        f"请为以下写作任务生成详细的内容大纲（Markdown 格式，使用 ## 和 ### 层级）：\n"
        f"标题：{task['title']}\n"
        f"字数要求：{task['word_count']}字（0 表示不限）\n"
        f"{_writing_style_context(task)}"
        f"内容要求：{task['content_req']}\n"
        f"只输出大纲，不要任何额外说明。"
    )

    async def generator():
        try:
            stream = await client.aio.models.generate_content_stream(
                model=settings.generation_model, contents=prompt
            )
            async for chunk in stream:
                if chunk.text:
                    yield _sse_chunk(chunk.text)
        except Exception as e:
            logger.exception("写作大纲生成失败: %s", e)
            yield f"data: 生成失败：{e}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.post("/tasks/{task_id}/generate_content")
async def generate_content(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")

    writing_content = await get_writing_content(task_id)
    reference_files = task.get("reference_files") or []
    if reference_files:
        query_text = f"{task['title']} {task['content_req']}"
        embedding = await get_embedding(embed_client, query_text)
        rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
        rag_text = "\n".join(r["content"] for r in rag_results)
    else:
        rag_text = ""

    current_content = writing_content["content"] if writing_content else ""
    title = task["title"]
    word_count = task["word_count"]
    content_req = task["content_req"]
    outline = task["outline"]
    style_block = _writing_style_context(task)

    sections = _parse_outline_sections(outline) if outline else []
    use_sectional = len(sections) >= 2 and (word_count == 0 or word_count >= 3000)
    gen_config = gtypes.GenerateContentConfig(max_output_tokens=65536)

    async def generator():
        if use_sectional:
            accumulated = ""
            for i, (sec_heading, sec_body) in enumerate(sections):
                # word_count>0 时按总字数均分；否则按这一章自己的细纲篇幅估一个下限——
                # 固定 2000 字不管细纲写了多详细都一样，细纲条目一多，2000 字根本不够
                # 展开，模型只能把每条要点压成一句话带过（实测出现过大纲被压缩成空洞
                # 概括的情况）。细纲写得越详细，说明作者想要的展开程度越高。
                per_section_words = (
                    max(1000, word_count // len(sections)) if word_count > 0
                    else max(2000, len(sec_body) * 4)
                )
                context_hint = (
                    f"\n已完成内容（仅供风格参考，勿重复）：\n...{accumulated[-1200:]}"
                    if accumulated else ""
                )
                sec_outline = f"{sec_heading}\n{sec_body}".strip()
                # 同 generate_section_content：字数是下限不是上限，大纲要点必须逐条
                # 实质展开，参考资料要实质引用，不能为了凑字数/怕超字数反过来压缩内容。
                outline_fidelity_note = (
                    "\n本章节大纲里列出的每一个要点都必须在正文中得到实质展开，不能整条"
                    "省略、合并压缩成一句话带过；字数目标是下限，不是上限——如果大纲要点"
                    "较多，可以适度超出目标字数以保证完整覆盖，不要反过来删减、压缩要点。"
                )
                rag_fidelity_note = (
                    "\n参考资料里的具体内容、数据、细节应该被实质性地引用、结合进正文，"
                    "不是仅供背景了解、写作时不体现。"
                ) if rag_text else ""
                if not current_content:
                    sec_prompt = (
                        f"请为以下写作任务创作指定章节内容（Markdown，直接输出含章节标题的完整章节）：\n"
                        f"文章标题：{title}{style_block}内容要求：{content_req}\n"
                        f"完整大纲：\n{outline}\n参考资料：\n{rag_text}{rag_fidelity_note}\n"
                        f"本章节大纲：\n{sec_outline}{outline_fidelity_note}\n"
                        f"本章节字数：约{per_section_words}字（第{i+1}/{len(sections)}章）"
                        f"{context_hint}\n直接输出本章节，不加任何额外说明。"
                    )
                else:
                    sec_prompt = (
                        f"请优化以下写作任务指定章节（Markdown，输出含章节标题的完整章节）：\n"
                        f"文章标题：{title}{style_block}内容要求：{content_req}\n"
                        f"完整大纲：\n{outline}\n参考资料：\n{rag_text}{rag_fidelity_note}\n"
                        f"本章节大纲：\n{sec_outline}{outline_fidelity_note}\n"
                        f"本章节字数：约{per_section_words}字（第{i+1}/{len(sections)}章）"
                        f"{context_hint}\n直接输出本章节完整内容，不加任何额外说明。"
                    )
                try:
                    stream = await client.aio.models.generate_content_stream(
                        model=settings.generation_model, contents=sec_prompt, config=gen_config,
                    )
                    async for chunk in stream:
                        if chunk.text:
                            accumulated += chunk.text
                            yield _sse_chunk(chunk.text)
                    accumulated += "\n\n"
                except Exception as e:
                    logger.exception("章节内容生成失败 (section %d): %s", i, e)
                    yield f"data: [章节{i+1}生成失败：{e}]\n\n"
                    return
        else:
            word_hint = f"（必须达到约{word_count}字，不得提前结束）" if word_count > 0 else "（内容尽量详尽充实）"
            outline_fidelity_note = (
                "\n内容大纲里列出的每一个要点都必须在正文中得到实质展开，不能整条省略、"
                "合并压缩成一句话带过；字数只是参考，不要为了控制篇幅反过来删减、压缩"
                "大纲要点。"
            )
            rag_fidelity_note = (
                "\n参考资料里的具体内容、数据、细节应该被实质性地引用、结合进正文，"
                "不是仅供背景了解、写作时不体现。"
            ) if rag_text else ""
            if not current_content:
                prompt = (
                    f"请根据以下设置创作一篇完整的文章（Markdown 格式）{word_hint}：\n"
                    f"标题：{title}\n字数：{word_count}字{style_block}"
                    f"内容要求：{content_req}\n内容大纲：\n{outline}{outline_fidelity_note}\n"
                    f"参考资料：\n{rag_text}{rag_fidelity_note}\n"
                    f"直接输出文章内容，不要任何额外说明。"
                )
            else:
                prompt = (
                    f"请根据以下设置优化现有文章内容（Markdown 格式，重新输出完整内容）{word_hint}：\n"
                    f"标题：{title}\n字数：{word_count}字{style_block}"
                    f"内容要求：{content_req}\n内容大纲：\n{outline}{outline_fidelity_note}\n"
                    f"参考资料：\n{rag_text}{rag_fidelity_note}\n"
                    f"当前内容（仅供参考，优化时可改动）：\n{current_content[:3000]}\n"
                    f"直接输出完整优化后的文章，不要任何额外说明。"
                )
            try:
                stream = await client.aio.models.generate_content_stream(
                    model=settings.generation_model, contents=prompt, config=gen_config,
                )
                async for chunk in stream:
                    if chunk.text:
                        yield _sse_chunk(chunk.text)
            except Exception as e:
                logger.exception("写作内容生成失败: %s", e)
                yield f"data: 生成失败：{e}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.post("/tasks/{task_id}/chat")
async def writing_task_chat(
    task_id: str,
    message: str = Form(...),
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")

    writing_content = await get_writing_content(task_id)
    current_content = writing_content["content"] if writing_content else ""

    reference_files = task.get("reference_files") or []
    rag_text = ""
    if reference_files:
        query_text = f"{message} {task['title']}"
        embedding = await get_embedding(embed_client, query_text)
        rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
        rag_text = "\n".join(r["content"] for r in rag_results)

    system_instruction = _chat_system_instruction("文章", "[WRITING_UPDATE_START]", "[WRITING_UPDATE_END]")

    content_block = (
        f"\n\n## 当前文章内容（共约 {len(current_content)} 字）\n\n{current_content}"
        if current_content else "\n\n## 当前文章内容\n\n（尚未生成内容）"
    )
    # 参考资料文件名单独列出、不依赖检索是否命中——本轮用户消息可能是"设置了哪些
    # 参考资料"这类元问题，跟资料本身内容语义不相关，向量检索大概率查不到任何片段，
    # 但模型至少该知道任务配置了哪些文件，而不是完全不知道这件事的存在。
    ref_files_block = (
        f"\n\n## 已设置的参考资料文件\n{chr(10).join('- ' + f for f in reference_files)}"
        if reference_files else ""
    )
    rag_block = f"\n\n## 参考资料检索到的相关片段\n\n{rag_text}" if rag_text else ""

    await save_message(task["session_id"], "user", message)
    context = await get_context(task["session_id"], limit=settings.max_history_turns)
    history_text = "\n".join(f"{c['role']}: {c['content']}" for c in context)
    history_block = (
        f"\n\n## 最近对话历史（判断是否已提出修改方案并获得同意时请参考）\n{history_text}"
        if history_text else ""
    )

    prompt = (
        f"## 写作任务\n"
        f"标题：{task['title']}\n"
        f"字数要求：{task['word_count']}字\n"
        f"{_writing_style_context(task)}"
        f"内容要求：{task['content_req']}\n"
        f"大纲：\n{task['outline']}"
        f"{content_block}"
        f"{ref_files_block}"
        f"{rag_block}"
        f"{history_block}"
        f"\n\n## 用户最新消息\n\n{message}"
    )

    try:
        answer = await generate_writing_chat_reply(prompt, system_instruction)
    except Exception as e:
        logger.exception("写作对话生成失败: %s", e)
        raise HTTPException(status_code=502, detail="AI 服务暂时不可用")

    display_answer = _extract_chat_display(
        answer, "[WRITING_UPDATE_START]", "[WRITING_UPDATE_END]",
        fallback="✓ 已根据你的指令修改了写作内容",
    )
    await save_message(task["session_id"], "assistant", display_answer)

    return {"answer": answer}


@writing_router.post("/tasks/{task_id}/format_content")
async def format_content(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    writing_content = await get_writing_content(task_id)
    if not writing_content or not writing_content.get("content"):
        raise HTTPException(status_code=404, detail="暂无内容可排版")
    raw = writing_content["content"]
    try:
        formatted = await asyncio.to_thread(_format_markdown_sync, raw)
    except Exception as e:
        logger.exception("排版失败: %s", e)
        raise HTTPException(status_code=500, detail=f"排版失败：{e}")
    version = await save_writing_content(task_id, formatted)
    return {"content": formatted, "version": version}


@writing_router.post("/tasks/{task_id}/generate_toc")
async def generate_toc(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")

    outline = task.get("outline") or ""
    if outline:
        prompt = (
            f"请根据以下详细内容大纲，提炼出一个简洁的写作目录（TOC）。\n"
            f"要求：仅列出主要章节标题（每行以 ## 开头），5-10 个，每行一个，不加编号，不加说明。\n\n"
            f"内容大纲：\n{outline}"
        )
    else:
        prompt = (
            f"请为以下写作任务生成写作目录（TOC），列出主要章节标题（每行以 ## 开头），5-10 个，每行一个。\n"
            f"文章标题：{task['title']}\n字数要求：{task['word_count']}字\n"
            f"内容要求：{task['content_req']}\n仅输出章节标题列表，不加任何额外说明。"
        )

    async def gen_toc():
        try:
            stream = await client.aio.models.generate_content_stream(
                model=settings.generation_model, contents=prompt
            )
            async for chunk in stream:
                if chunk.text:
                    yield _sse_chunk(chunk.text)
        except Exception as e:
            logger.exception("TOC 生成失败: %s", e)
            yield f"data: 生成失败：{e}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen_toc(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.post("/tasks/{task_id}/generate_outline_from_toc")
async def generate_outline_from_toc(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    if not (task.get("toc") or "").strip():
        raise HTTPException(status_code=400, detail="请先保存写作目录（TOC）")

    prompt = (
        f"请根据以下写作目录，为每个章节生成详细的内容大纲（使用 ## 和 ### Markdown 层级）：\n"
        f"文章标题：{task['title']}\n字数要求：{task['word_count']}字（0 表示不限）\n"
        f"{_writing_style_context(task)}内容要求：{task['content_req']}\n\n"
        f"写作目录：\n{task['toc']}\n\n仅输出完整的 Markdown 大纲，不加任何额外说明。"
    )

    async def gen_outline():
        try:
            stream = await client.aio.models.generate_content_stream(
                model=settings.generation_model, contents=prompt
            )
            async for chunk in stream:
                if chunk.text:
                    yield _sse_chunk(chunk.text)
        except Exception as e:
            logger.exception("从 TOC 生成大纲失败: %s", e)
            yield f"data: 生成失败：{e}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen_outline(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.get("/tasks/{task_id}/sections")
async def list_sections(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    sections = await get_writing_sections(task_id)
    return [_serialize_row(s) for s in sections]


@writing_router.patch("/tasks/{task_id}/sections/{section_id}")
async def patch_section(
    task_id: str,
    section_id: str,
    payload: UpdateSectionRequest,
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    data = payload.dict(exclude_none=True)
    if not data:
        return {"success": True}

    # The DB writer synchronizes headings for every content entry point.
    # Compute response metadata here so the editor also refreshes its settings.
    heading_synced = None
    if ("content" in data or data.get("status") == "confirmed") and "heading" not in data:
        section = await get_writing_section(section_id, task_id)
        if not section:
            raise HTTPException(status_code=404, detail="段落不存在")
        heading = section_heading_from_content(data.get("content", section.get("content", "")))
        if heading and heading != section["heading"]:
            heading_synced = {"old": section["heading"], "new": heading}
    if not await update_writing_section(section_id, task_id, **data):
        raise HTTPException(status_code=404, detail="段落不存在")

    # Confirmation itself is deterministic. Only material edits since the previous
    # confirmed text may request optional local-outline advice from the model.
    outline_review = None
    if data.get("status") == "confirmed":
        section_now = await get_writing_section(section_id, task_id)
        final_content = (section_now or {}).get("content") or ""
        if final_content.strip():
            baseline = section_now.get("outline_review_baseline")
            reason = outline_review_reason(baseline, final_content)
            if reason:
                task = await get_writing_task(task_id, user["id"])
                if task:
                    try:
                        outline_review = await _check_outline_drift(
                            task, await get_writing_sections(task_id), section_id,
                            section_now["heading"], final_content, previous_content=baseline,
                        )
                    except Exception as exc:
                        logger.warning("大纲检查失败（%s），不影响确认", type(exc).__name__)
            # Remember even a skipped/rejected review so toggling confirmation cannot
            # rerun it. A concurrent edit or unconfirm invalidates an in-flight result.
            if not await record_outline_review_baseline(
                section_id, task_id, final_content, section_now.get("sub_outline"),
            ):
                outline_review = None

    return {"success": True, "heading_synced": heading_synced, "outline_review": outline_review}


_SECTION_IMAGE_CONTENT_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


@writing_router.get("/tasks/{task_id}/sections/{section_id}/images")
async def list_section_images(
    task_id: str,
    section_id: str,
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    if not await get_writing_section(section_id, task_id):
        raise HTTPException(status_code=404, detail="段落不存在")
    rows = await get_writing_section_images(section_id)
    return [
        {
            "marker_text": r["marker_text"],
            "prompt": r["prompt"],
            "image_url": ("/" + r["image_path"]) if r.get("image_path") else None,
        }
        for r in rows
    ]


@writing_router.post("/tasks/{task_id}/sections/{section_id}/images/generate-prompt")
async def generate_section_image_prompt(
    task_id: str,
    section_id: str,
    payload: GenerateImagePromptRequest,
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    section = await get_writing_section(section_id, task_id)
    if not section:
        raise HTTPException(status_code=404, detail="段落不存在")

    marker_text = payload.marker_text.strip()
    if not marker_text:
        raise HTTPException(status_code=400, detail="配图描述为空")

    reference_files = task.get("reference_files") or []
    rag_text = ""
    if reference_files:
        q = f"{task['title']} {section['heading']} {marker_text}"
        embedding = await get_embedding(embed_client, q)
        rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
        rag_text = "\n".join(r["content"] for r in rag_results)

    prompt = (
        "你是文章配图 prompt 撰写助手。任务：为文章中的一处配图需求生成一段可以直接交给"
        "图像生成模型执行的 image-gen prompt。\n"
        f"文章标题：{task['title']}\n本章节标题：{section['heading']}\n"
        f"本章节正文（配图要和这段内容相关）：\n{section.get('content', '')}\n"
        f"参考资料：\n{rag_text}\n这处配图的需求描述：{marker_text}\n"
        "请先理解这处配图具体要表达什么内容，结合正文和参考资料整理出必要的细节"
        "（涉及的具体人名、结构、数据等），再给出一段完整、具体、可以直接执行的 prompt"
        "（视觉描述部分用英文，图上需要出现的中文文字保留中文）。"
        "只输出最终 prompt 文本本身，不要解释、不要加引号、不要输出思考过程。"
    )
    try:
        resp = await client.aio.models.generate_content(model=settings.generation_model, contents=prompt)
        generated = (resp.text or "").strip()
    except Exception as e:
        logger.exception("配图 prompt 生成失败: %s", e)
        raise HTTPException(status_code=502, detail=f"生成失败：{e}")
    if not generated:
        raise HTTPException(status_code=502, detail="生成结果为空，请重试")
    return {"prompt": generated}


@writing_router.patch("/tasks/{task_id}/sections/{section_id}/images")
async def save_section_image_prompt(
    task_id: str,
    section_id: str,
    payload: SaveImagePromptRequest,
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    if not await get_writing_section(section_id, task_id):
        raise HTTPException(status_code=404, detail="段落不存在")
    marker_text = payload.marker_text.strip()
    if not marker_text:
        raise HTTPException(status_code=400, detail="配图描述为空")
    await upsert_writing_section_image_prompt(section_id, marker_text, payload.prompt)
    return {"success": True}


@writing_router.post("/tasks/{task_id}/sections/{section_id}/images/upload")
async def upload_section_image(
    task_id: str,
    section_id: str,
    marker_text: str = Form(...),
    file: UploadFile = File(...),
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    if not await get_writing_section(section_id, task_id):
        raise HTTPException(status_code=404, detail="段落不存在")
    marker_text = marker_text.strip()
    if not marker_text:
        raise HTTPException(status_code=400, detail="配图描述为空")

    ext = _SECTION_IMAGE_CONTENT_TYPES.get(file.content_type)
    if not ext:
        raise HTTPException(status_code=400, detail="仅支持上传 PNG/JPEG/WEBP 图片")

    content = await file.read()
    max_mb = user["max_file_size_mb"] if user["max_file_size_mb"] is not None else 10
    if max_mb > 0 and len(content) > max_mb * 1024 * 1024:
        size_mb = round(len(content) / 1024 / 1024, 1)
        raise HTTPException(status_code=413, detail=f"文件大小 {size_mb}MB 超过上限 {max_mb}MB")

    image_id = str(uuid.uuid4())
    save_dir = settings.base_dir / "static" / "writing_images" / user["username"] / task_id
    save_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{image_id}.{ext}"
    (save_dir / filename).write_bytes(content)
    relative_path = str(Path("static") / "writing_images" / user["username"] / task_id / filename)

    await upsert_writing_section_image_file(section_id, marker_text, relative_path)
    return {"image_url": "/" + relative_path, "marker_text": marker_text}


_OUTLINE_DRIFT_PROMPT_TMPL = """你是当前章节的保守大纲维护助手。用户已确认正文；你的任务是判断旧细纲是否确实遗漏或违背了本次实质编辑，不是把正文重新归类成一份你偏好的历史/主题提纲。

文章标题：{title}
当前章节：{current_heading}
已保存的本段细纲：
{sub_outline}

触发原因：{change_reason}
上次确认/编辑前的完整正文：
{previous_content}

当前完整正文（这是唯一事实依据，含结尾，不得忽略末尾章节）：
{current_content}

程序提取的实际小标题（必须逐字、按层级与顺序保留）：
{headings}

规则：
1. 默认不调整。措辞、局部事实细节、补充例证、文风变化不要求大纲改变。只有旧细纲已无法描述实际章节结构或核心主题时才建议更新；若旧细纲仍适用，回答否。
2. 建议必须覆盖当前正文中所有 ### 及更深层小标题，标题原文、数量、层级、顺序完全不变；每个小标题下只概括该节实际写到的内容。不能虚构、遗漏、合并或改名；尤其不能把篇幅靠后的章节丢掉。
3. 不要重述当前章节的 ## 总标题，不修改其它章节，不提整体大纲，不回填其它章节。当前没有小标题时，不另造小标题。
4. 回答是时必须提供可在当前正文中逐字找到的一段原文作为依据（12—400字），说明旧细纲为何不再适用。建议只是提案，不改变正文。

严格输出以下字段，不加代码围栏：
需要调整：是/否
调整原因：<具体说明，或无>
依据原文：<逐字复制的原文，不加引号，或无>
本段大纲建议：
<以实际 ### 小标题组织的细纲；不需要调整就写无>
"""


def _review_hash(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


async def _check_outline_drift(
    task: dict, all_secs: list[dict], current_section_id: str, current_heading: str,
    current_content: str, previous_content: str | None = None,
) -> dict | None:
    section = next((s for s in all_secs if str(s["id"]) == current_section_id), None)
    if section is None:
        return None
    # Never truncate evidence: if a chapter is too large, skip optional advice.
    if len(current_content) + len(previous_content or "") > 120000:
        logger.info("章节过长，跳过自动大纲建议以避免截断原文")
        return None
    headings = "\n".join("#" * level + " " + heading for level, heading in markdown_headings(current_content))
    prompt = _OUTLINE_DRIFT_PROMPT_TMPL.format(
        title=task.get("title", ""), current_heading=current_heading,
        sub_outline=section.get("sub_outline") or "（无）",
        change_reason=outline_review_reason(previous_content, current_content) or "章节结构核对",
        previous_content=previous_content or "（无）", current_content=current_content,
        headings=headings or "（无小标题，不得另外编造）",
    )
    async with asyncio.timeout(60):
        resp = await client.aio.models.generate_content(
            model=settings.generation_model, contents=prompt,
            config=gtypes.GenerateContentConfig(max_output_tokens=8192, temperature=0),
        )
    text = resp.text or ""
    if not re.search(r"(?m)^需要调整[：:]\s*是\s*$", text):
        return None
    suggestion = re.search(r"(?m)^本段大纲建议[：:]\s*\n?([\s\S]+)$", text)
    evidence = re.search(r"(?m)^依据原文[：:]\s*(.+)$", text)
    reason = re.search(r"(?m)^调整原因[：:]\s*(.+)$", text)
    if not suggestion or not evidence or not reason:
        return None
    local_outline = suggestion.group(1).strip()
    quote = evidence.group(1).strip()
    if not valid_local_outline(local_outline, current_content) or not (12 <= len(quote) <= 400) or quote not in current_content:
        logger.info("丢弃大纲建议：小标题不匹配或依据无法在正文中核实")
        return None
    return {
        "section_id": current_section_id, "section_suggestion": local_outline,
        "overall_suggestion": None, "retrofits": [], "reason": reason.group(1).strip(),
        "review_content_hash": _review_hash(current_content),
        "review_sub_outline_hash": _review_hash(section.get("sub_outline")),
    }


@writing_router.post("/tasks/{task_id}/sections/{section_id}/generate")
async def generate_section_content(
    task_id: str,
    section_id: str,
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    section = await get_writing_section(section_id, task_id)
    if not section:
        raise HTTPException(status_code=404, detail="段落不存在")

    reference_files = task.get("reference_files") or []
    rag_text = ""
    if reference_files:
        q = f"{task['title']} {section['heading']} {task['content_req']}"
        embedding = await get_embedding(embed_client, q)
        rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
        rag_text = "\n".join(r["content"] for r in rag_results)

    # Previous section's full content for continuity——不再只取结尾 800 字：段落可能被
    # 人工编辑过，实际内容才是权威的衔接依据，摘要容易漏掉编辑后才加进去的关键信息。
    all_secs = await get_writing_sections(task_id)
    idx = section["section_index"]
    prev_section = None
    for s in all_secs:
        if s["section_index"] < idx and (s.get("content") or "").strip():
            prev_section = s
    prev_full = (prev_section or {}).get("content", "")

    heading = section["heading"]
    sub_outline = section.get("sub_outline") or ""
    sec_outline = (f"## {heading}\n{sub_outline}").strip() if sub_outline else f"## {heading}"

    wc_target = section.get("word_count_target") or 0
    if wc_target == 0:
        wc = (task.get("word_count") or 0)
        if wc > 0 and all_secs:
            wc_target = wc // len(all_secs)
        else:
            # 之前不管细纲写了多详细都固定给 2000 字，细纲条目一多（比如这段细纲列了
            # 十几个要点），2000 字根本不够展开，模型只能把每条压成一句话带过，出现过
            # "详细分条大纲被压缩成几句话空洞概括"的情况。按细纲本身的篇幅估一个更
            # 合理的下限——细纲写得越详细，说明作者想要的展开程度越高。
            wc_target = max(2000, len(sub_outline) * 4)

    # 字数目标只是下限参考，不是硬上限——防止模型为了不超字数反过来删减、压缩大纲
    # 要点，这是实测出现过的真实问题：大纲被大幅压缩、内容空洞、参考资料引用不足。
    outline_fidelity_note = (
        "\n本章节大纲里列出的每一个要点都必须在正文中得到实质展开，不能整条省略、"
        "合并压缩成一句话带过，或者只重复标题字面不展开论述；大纲的大点/子点层级"
        "关系应该体现在正文详略安排上。字数目标是下限，不是上限——如果大纲要点较多、"
        "内容确实丰富，可以适度超出目标字数以保证完整覆盖，不要为了凑够或卡在目标"
        "字数而反过来删减、压缩大纲要点。"
    )
    rag_fidelity_note = (
        "\n参考资料里的具体内容、数据、细节应该被实质性地引用、结合进正文来充实论述，"
        "不是仅供背景了解、写作时不体现。"
    ) if rag_text else ""
    if prev_full and prev_section and prev_section.get("status") == "confirmed":
        # 紧邻的上一段已经被作者确认定稿——不只是"衔接依据"，更代表作者认可的最终
        # 文字风格，权重应该比一般的"上一段草稿"更高，明确提示模型先读一遍再动笔。
        context_hint = (
            f"\n上一段落《{prev_section['heading']}》已被作者确认定稿，代表本文目前被认可的"
            f"文字表达、语气和行文风格——请先仔细阅读并自然衔接；文风仅参考其中符合当前风格要求的部分，"
            f"若旧文风与当前风格要求冲突，以当前要求为准。事实衔接若与完整大纲有出入，以实际内容为准："
            f"\n{prev_full}"
        )
    elif prev_full:
        context_hint = (
            f"\n上一段落的完整实际内容（务必据此衔接；如果它与上面\"完整大纲\"的描述有出入，"
            f"以这段实际内容为准——大纲仅供参考，可能因为人工编辑没有同步更新）：\n{prev_full}"
        )
    else:
        context_hint = ""

    # 其它已确认定稿的章节（不含上面已经完整给出的紧邻上一段，避免同一段内容重复占用
    # prompt）——定稿内容代表作者认可的最终文字表达/呈现方式，即便不是紧邻章节，也该
    # 作为风格参考，而不只是最近一段草稿的衔接。每段截断到 1500 字：这里要的是"文风"，
    # 不需要通篇原文，避免章节数一多把 prompt 撑得过大。
    other_confirmed = [
        s for s in all_secs
        if str(s["id"]) != section_id
        and (not prev_section or s["id"] != prev_section["id"])
        and s.get("status") == "confirmed"
        and (s.get("content") or "").strip()
    ]
    confirmed_style_hint = ""
    if other_confirmed:
        ref_block = "\n\n".join(
            f"## {s['heading']}\n{s['content'][:1500]}" for s in other_confirmed
        )
        confirmed_style_hint = (
            f"\n以下是作者已确认定稿的其它章节内容，代表本文认可的文字表达、用词习惯、"
            f"句式风格——只参考其中符合当前风格要求的写法，冲突时以当前风格要求为准"
            f"（不要求承接这些章节的内容）："
            f"\n{ref_block}\n"
        )

    _style_block = _writing_style_context(task)
    prompt = (
        f"请为以下写作任务创作指定章节内容（Markdown，直接输出含 ## 章节标题的完整章节）：\n"
        f"文章标题：{task['title']}{_style_block}{confirmed_style_hint}内容要求：{task['content_req']}\n"
        f"完整大纲：\n{task.get('outline', '')}\n参考资料：\n{rag_text}{rag_fidelity_note}\n"
        f"本章节大纲：\n{sec_outline}{outline_fidelity_note}\n本章节字数：约{wc_target}字"
        f"{context_hint}\n直接输出本章节完整内容，不加任何额外说明。"
    )
    gen_config = gtypes.GenerateContentConfig(max_output_tokens=65536)
    accumulated: list[str] = []

    async def gen_section():
        try:
            stream = await client.aio.models.generate_content_stream(
                model=settings.generation_model, contents=prompt, config=gen_config,
            )
            async for chunk in stream:
                if chunk.text:
                    accumulated.append(chunk.text)
                    yield _sse_chunk(chunk.text)
        except Exception as e:
            logger.exception("章节内容生成失败: %s", e)
            yield f"data: 生成失败：{e}\n\n"
            yield "data: [DONE]\n\n"
            return
        full_content = "".join(accumulated)
        if full_content:
            await update_writing_section(section_id, task_id, content=full_content, status="draft")
            # 大纲一致性检查不在这里跑——生成本该是"照着大纲写"，AI 刚吐出来、用户还
            # 没看过的内容不该反过来倒逼大纲跟着改，容易出现"大幅改动、本末倒置"的
            # 情况（AI 把细纲压缩成几句话就提议大纲大改，而实际上只是这次生成没写全）。
            # 只在用户明确点"确认"、表示对这段内容定过稿之后，才值得让 AI 判断是否要
            # 跟进调整大纲——见 patch_section。
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen_section(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.post("/tasks/{task_id}/sections/{section_id}/apply_outline_review")
async def apply_outline_review(
    task_id: str,
    section_id: str,
    payload: ApplyOutlineReviewRequest,
    user: dict = Depends(require_write_access),
):
    """应用 _check_outline_drift 提出的大纲调整建议（检查本身由 patch_section 的确认动作触发）。

    本段 scope 不应用其它段 retrofits。整体 scope 保留旧版协调/确认管线，
    自动检查不产生整体建议；任何 scope 都不改写正文。
    """
    await _ensure_task_owner(task_id, user["id"])
    section = await get_writing_section(section_id, task_id)
    if not section:
        raise HTTPException(status_code=404, detail="段落不存在")
    if payload.scope not in ("section", "overall"):
        raise HTTPException(status_code=400, detail="scope 必须是 section 或 overall")
    if ((payload.review_content_hash and payload.review_content_hash != _review_hash(section.get("content")))
            or (payload.review_sub_outline_hash and payload.review_sub_outline_hash != _review_hash(section.get("sub_outline")))):
        raise HTTPException(status_code=409, detail="正文或大纲已变更，这份建议已过期，请刷新后重新检查")

    if payload.scope == "section":
        if payload.section_suggestion is not None and not valid_local_outline(payload.section_suggestion, section.get("content") or ""):
            raise HTTPException(status_code=400, detail="建议的小标题与当前正文不一致，未应用")
        await update_writing_section(
            section_id, task_id, sync_content_heading=True, sync_derived=False,
            sub_outline=(payload.section_suggestion if payload.section_suggestion is not None
                         else section.get("sub_outline", "")),
        )
        outline_text, toc_text = await sync_task_derived_texts(task_id)
        # sync_task_derived_texts 打了一个比这次改动更晚的 outline_updated_at/
        # toc_updated_at；不重新戳一下本段的 last_generated_at，isSectionStale()
        # 会把这次"应用建议"本身误判成"大纲改了、这段过期了"（同 patch_section）。
        await touch_section_generated_at(section_id, task_id)
        return {"success": True, "outline": outline_text, "toc": toc_text}

    for r in payload.retrofits:
        sid = r.get("section_id")
        if sid and sid != section_id:
            await update_writing_section(sid, task_id, sub_outline=r.get("new_sub_outline", ""))

    # scope == "overall"：复用已有的整篇大纲协调管线（标题重排/改名的对齐算法，以及
    # 现成的 >3 高风险归档确认网关）——一次 AI 提议的整体重写不该比人工编辑更值得信任，
    # 所以不跳过这道阈值检查。
    parsed = _parse_outline_sections(payload.overall_suggestion or "")
    if not parsed:
        raise HTTPException(status_code=400, detail="整体大纲解析失败（未识别到任何 \"## \" 标题），未做任何修改")
    headings = [h[3:].strip() for h, _ in parsed]
    bodies = [b for _, b in parsed]
    result = await reconcile_writing_sections(task_id, headings, bodies, confirm=payload.confirm_reconcile)
    if result["needs_confirm"]:
        return {"success": False, "needs_confirm": True, "reconcile_preview": result}
    # 和上面 scope=="section" 分支同一个坑：reconcile_writing_sections 内部会调
    # sync_task_derived_texts，把 outline_updated_at/toc_updated_at 打成比这段
    # last_generated_at 更晚的 NOW()。这次整体重写恰恰是因为这段刚生成/编辑/确认的
    # 内容才触发的，它不可能相对自己"过时"——只补这一段，其它被这次整体重写改了
    # sub_outline 的段落该标"过期"就继续标（那是提醒用户"计划变了，回头看看"，
    # 是正确的信号，不受这次修复影响）。
    await touch_section_generated_at(section_id, task_id)
    return {"success": True, "reconcile": result}


@writing_router.post("/tasks/{task_id}/sections/{section_id}/dismiss_stale")
async def dismiss_section_stale(
    task_id: str,
    section_id: str,
    user: dict = Depends(require_write_access),
):
    """只关闭"⚠ 过期"提示，不改正文/heading/status，不触发任何大纲同步或一致性检查。

    isSectionStale()（前端）纯粹是"大纲/目录更新时间 > 本段最后生成时间"的比较，
    没有独立的"已忽略"标记；唯一让它变回 false 的办法之前是编辑正文或点"确认"——
    但很多时候这段内容根本不需要改，而点"确认"现在还会顺带触发一次大纲一致性
    检查（见 patch_section），检查又可能建议改大纲，改大纲又会让其它段落全部
    重新标"过期"，容易形成死循环。复用 touch_section_generated_at 这个既有原语
    （只把 last_generated_at 打成 NOW()）就是这里要的语义："我看过了，这段不需要
    跟进，不用再提醒我"。
    """
    await _ensure_task_owner(task_id, user["id"])
    if not await get_writing_section(section_id, task_id):
        raise HTTPException(status_code=404, detail="段落不存在")
    await touch_section_generated_at(section_id, task_id)
    return {"success": True}


@writing_router.post("/tasks/{task_id}/sections/{section_id}/format")
async def format_section_content(
    task_id: str,
    section_id: str,
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    section = await get_writing_section(section_id, task_id)
    if not section or not section.get("content"):
        raise HTTPException(status_code=404, detail="段落内容不存在")
    try:
        formatted = await asyncio.to_thread(_format_markdown_sync, section["content"])
    except Exception as e:
        logger.exception("段落排版失败: %s", e)
        raise HTTPException(status_code=500, detail=f"排版失败：{e}")
    await update_writing_section(section_id, task_id, content=formatted)
    return {"content": formatted}


@writing_router.post("/tasks/{task_id}/sections/{section_id}/chat")
async def section_chat(
    task_id: str,
    section_id: str,
    message: str = Form(...),
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    section = await get_writing_section(section_id, task_id)
    if not section:
        raise HTTPException(status_code=404, detail="段落不存在")

    reference_files = task.get("reference_files") or []
    rag_text = ""
    if reference_files:
        embedding = await get_embedding(embed_client, f"{message} {section['heading']}")
        rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
        rag_text = "\n".join(r["content"] for r in rag_results)

    system_instruction = _chat_system_instruction(
        "章节", "[SECTION_UPDATE_START]", "[SECTION_UPDATE_END]",
        content_note="，须包含 ## 章节标题",
    )
    system_instruction += (
        "\n\n【段落对话的持续语境】\n"
        "我们正在围绕用户当前放大的这一段落进行写作、修改和打磨。每一轮都保持这一语境，"
        "以本轮提供的当前章节标题、章节大纲和已保存正文为准。\n"
        "除非用户明确切换话题，用户的提问、修改建议、细节追问、事实核实、用词和写作风格讨论，"
        "都默认是在为当前段落的写作服务；不要把省略了段落名称的追问当成无关的通用问题。"
        "例如“这里具体指什么”“能否更生动”“这种风格合适吗”，应结合当前已保存正文中的"
        "具体内容、任务风格和内容要求回答，必要时使用提供的参考资料片段或联网核实。\n"
        "对于“这里”“这一段”“这样写”等指代，优先结合当前段落与相关对话历史理解；"
        "只有存在多个合理解释且会影响回答时才简短澄清，不反复询问用户正在讨论哪一段。"
        "历史可能包含其他段落或全文讨论，不要将那些内容误当成本轮的目标段落。\n"
        "仅以提供的已保存正文为写作依据，不假设能看到编辑窗口中的未保存草稿。"
        "讨论、评价、细节追问本身不构成修改授权，仍严格遵守先提出方案、获得确认后再输出修改标记的规则。"
        "自然地体现上述语境即可，无需在每次答复开头重复声明。"
    )

    content_block = (
        f"\n\n## 当前章节内容\n\n{section.get('content', '')}"
        if section.get("content") else "\n\n## 当前章节内容\n\n（尚未生成内容）"
    )
    # 同 writing_task_chat：文件名单独列出、不依赖检索是否命中，避免模型对"设置了
    # 哪些参考资料"这类元问题完全没有信息来源。
    ref_files_block = (
        f"\n\n## 已设置的参考资料文件\n{chr(10).join('- ' + f for f in reference_files)}"
        if reference_files else ""
    )
    rag_block = f"\n\n## 参考资料检索到的相关片段\n\n{rag_text}" if rag_text else ""

    await save_message(task["session_id"], "user", message)
    context = await get_context(task["session_id"], limit=settings.max_history_turns)
    history_text = "\n".join(f"{c['role']}: {c['content']}" for c in context)
    history_block = (
        f"\n\n## 最近对话历史（判断是否已提出修改方案并获得同意时请参考）\n{history_text}"
        if history_text else ""
    )

    prompt = (
        f"## 写作任务\n标题：{task['title']}\n{_writing_style_context(task)}内容要求：{task['content_req']}\n"
        f"## 当前章节：{section['heading']}\n章节大纲：{section.get('sub_outline', '')}"
        f"{content_block}{ref_files_block}{rag_block}{history_block}\n\n## 用户最新消息\n\n{message}"
    )

    try:
        answer = await generate_writing_chat_reply(prompt, system_instruction)
    except Exception as e:
        logger.exception("章节对话生成失败: %s", e)
        raise HTTPException(status_code=502, detail="AI 服务暂时不可用")

    display_answer = _extract_chat_display(
        answer, "[SECTION_UPDATE_START]", "[SECTION_UPDATE_END]",
        fallback="✓ 已根据你的指令修改了该段落内容",
    )
    await save_message(task["session_id"], "assistant", display_answer)

    return {"answer": answer}


@writing_router.post("/tasks/{task_id}/sections/{section_id}/images/chat")
async def section_image_chat(
    task_id: str,
    section_id: str,
    message: str = Form(...),
    marker_text: str = Form(...),
    current_prompt: str = Form(""),
    user: dict = Depends(require_write_access),
):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    section = await get_writing_section(section_id, task_id)
    if not section:
        raise HTTPException(status_code=404, detail="段落不存在")

    reference_files = task.get("reference_files") or []
    rag_text = ""
    if reference_files:
        embedding = await get_embedding(embed_client, f"{message} {section['heading']} {marker_text}")
        rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
        rag_text = "\n".join(r["content"] for r in rag_results)

    system_instruction = _chat_system_instruction(
        "这处配图的 Prompt", "[IMAGE_PROMPT_UPDATE_START]", "[IMAGE_PROMPT_UPDATE_END]",
    )

    content_block = (
        f"\n\n## 当前 Prompt 草稿\n\n{current_prompt}"
        if current_prompt else "\n\n## 当前 Prompt 草稿\n\n（尚未生成）"
    )
    rag_block = f"\n\n## 参考资料片段\n\n{rag_text}" if rag_text else ""

    await save_message(task["session_id"], "user", message)
    context = await get_context(task["session_id"], limit=settings.max_history_turns)
    history_text = "\n".join(f"{c['role']}: {c['content']}" for c in context)
    history_block = (
        f"\n\n## 最近对话历史（判断是否已提出修改方案并获得同意时请参考）\n{history_text}"
        if history_text else ""
    )

    prompt = (
        f"## 写作任务\n标题：{task['title']}\n{_writing_style_context(task)}内容要求：{task['content_req']}\n"
        f"## 当前章节：{section['heading']}\n## 这处配图的需求描述：{marker_text}"
        f"{content_block}{rag_block}{history_block}\n\n## 用户最新消息\n\n{message}"
    )

    try:
        answer = await generate_writing_chat_reply(prompt, system_instruction)
    except Exception as e:
        logger.exception("配图 Prompt 对话生成失败: %s", e)
        raise HTTPException(status_code=502, detail="AI 服务暂时不可用")

    display_answer = _extract_chat_display(
        answer, "[IMAGE_PROMPT_UPDATE_START]", "[IMAGE_PROMPT_UPDATE_END]",
        fallback="✓ 已根据你的指令修改了这段 Prompt",
    )
    await save_message(task["session_id"], "assistant", display_answer)

    return {"answer": answer}


_DISTILL_SYSTEM = """你是专业文体风格分析师。基于提供的材料，提炼出写作Agent可直接调用的「风格技能手册」。
输出 Markdown，结构严格如下（每节 2-3 条，每条一句话，具体可操作）：

## 语气与腔调
- ...

## 句式结构
- ...

## 词汇风格
- ...

## 叙事节奏
- ...

## 过渡与衔接
- ...

## 结构模式
- ...

当前风格描述是最高依据；参考原文只提供不与当前描述冲突的写法示例。
仅输出手册内容，不加任何说明或前言。"""


async def _style_handbook_chunks(task: dict):
    parts = []
    if (task.get("style_req") or "").strip():
        parts.append(f"【当前风格描述（最高依据）】\n{task['style_req']}")
    if (task.get("style_source_text") or "").strip():
        parts.append(f"【参考原文节选】\n{task['style_source_text'][:4000]}")
    async with asyncio.timeout(90):
        stream = await client.aio.models.generate_content_stream(
            model=settings.generation_model, contents="\n\n".join(parts),
            config=gtypes.GenerateContentConfig(system_instruction=_DISTILL_SYSTEM, max_output_tokens=4096),
        )
        async for chunk in stream:
            if chunk.text:
                yield chunk.text


async def _store_current_style_handbook(task: dict, handbook: str) -> bool:
    return await update_style_skills(
        str(task["id"]), handbook,
        expected_style_req=task.get("style_req") or "",
        expected_source_text=task.get("style_source_text") or "",
    )


async def _save_task_settings(task_id: str, user_id: int, data: dict) -> dict | None:
    previous = await get_writing_task(task_id, user_id) if "style_req" in data else None
    if not await update_writing_task(task_id, user_id, **data):
        raise HTTPException(status_code=404, detail="写作任务不存在")
    if "style_req" not in data:
        return None
    task = await get_writing_task(task_id, user_id)
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")
    if (previous and previous.get("style_req") == task.get("style_req")
            and (task.get("style_skills") or "").strip()):
        return None
    # The source update has already invalidated the old handbook in one SQL write.
    # During generation or on failure every consumer uses the latest raw requirement.
    if not (task.get("style_req") or "").strip() and not (task.get("style_source_text") or "").strip():
        stored = await _store_current_style_handbook(task, "")
        return {"status": "cleared" if stored else "superseded"}
    try:
        handbook = "".join([chunk async for chunk in _style_handbook_chunks(task)]).strip()
        if not handbook:
            raise ValueError("Empty style handbook")
        stored = await _store_current_style_handbook(task, handbook)
        return {"status": "ready" if stored else "superseded"}
    except Exception as exc:
        logger.warning("自动风格蒸馏失败（%s），使用当前风格要求", type(exc).__name__)
        return {"status": "failed", "message": "风格已保存，手册更新失败；当前使用最新风格要求，可稍后重试蒸馏。"}


_READABILITY_PROMPT_TMPL = """你是专业中文文章阅读体验评审师。请评审以下文章：

{content}

评估五个维度：逻辑连贯性、段落长度（建议150-300字/段）、重复表达、标题内容一致性、整体流畅度。

输出格式（严格遵守，不可增删字段）：
评分：[0-100整数]
问题：
- [具体问题，标注段落位置]
- [...]
总结：[1-2句整体评价]"""

_STYLE_COMPARE_PROMPT_TMPL = """你是风格对照专家。将【待评估文章】与【风格参考资料】进行深度对照分析。

{style_ref}

【待评估文章节选】
{content}

评估四个维度（每项0-100分）：语气腔调匹配度、句式结构相似度、词汇风格一致性、叙事节奏吻合度。

输出格式（严格遵守）：
总分：[四维平均，0-100整数]
语气腔调：[分数] - [一句具体分析]
句式结构：[分数] - [一句具体分析]
词汇风格：[分数] - [一句具体分析]
叙事节奏：[分数] - [一句具体分析]
重点改进：
- [最重要改进建议，附原文改法示例]
- [改进建议2]
- [改进建议3]"""


@writing_router.post("/tasks/{task_id}/distill_style")
async def distill_style(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")

    style_req = (task.get("style_req") or "").strip()
    source_text = (task.get("style_source_text") or "").strip()
    if not style_req and not source_text:
        raise HTTPException(status_code=400, detail="请先设置风格要求或通过 URL/文件生成风格描述")

    async def gen_distill():
        accumulated = []
        try:
            async for text in _style_handbook_chunks(task):
                accumulated.append(text)
                yield _sse_chunk(text)
            handbook = "".join(accumulated).strip()
            if not handbook:
                raise ValueError("风格手册为空")
            if not await _store_current_style_handbook(task, handbook):
                raise ValueError("风格已在另一请求中更新，本次旧结果未保存，请重新蒸馏")
        except Exception as exc:
            logger.warning("手动风格蒸馏失败（%s）", type(exc).__name__)
            yield _sse_chunk("[ERROR] 风格蒸馏未成功保存，请刷新后重试。")
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen_distill(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.post("/tasks/{task_id}/evaluate")
async def evaluate_content(task_id: str, section_id: Optional[str] = None, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    task = await get_writing_task(task_id, user["id"])
    if not task:
        raise HTTPException(status_code=404, detail="写作任务不存在")

    if section_id:
        section = await get_writing_section(section_id, task_id)
        if not section or not (section.get("content") or "").strip():
            raise HTTPException(status_code=400, detail="该段落暂无内容可评估")
        content = section["content"]
    else:
        content_data = await get_writing_content(task_id)
        content = (content_data.get("content") or "") if content_data else ""
        if not content.strip():
            raise HTTPException(status_code=400, detail="暂无内容可评估")

    style_skills = (task.get("style_skills") or "").strip()
    style_req = (task.get("style_req") or "").strip()
    style_source = (task.get("style_source_text") or "").strip()
    reference_files = task.get("reference_files") or []

    rag_text = ""
    if reference_files and (style_skills or style_req or style_source):
        try:
            embedding = await get_embedding(embed_client, "写作风格 语气 句式 词汇 叙述")
            rag_results = await query_rag_by_files(embedding, user["id"], reference_files)
            rag_text = "\n".join(r["content"] for r in rag_results)
        except Exception:
            pass

    async def gen_eval():
        # --- Stage 1: Readability ---
        yield f"data: {json.dumps({'type':'stage','stage':'readability','status':'running'}, ensure_ascii=False)}\n\n"
        readability_score, readability_report = 0, ""
        try:
            prompt = _READABILITY_PROMPT_TMPL.format(content=content[:8000])
            resp = await client.aio.models.generate_content(
                model=settings.generation_model,
                contents=prompt,
                config=gtypes.GenerateContentConfig(max_output_tokens=2048),
            )
            readability_report = resp.text or ""
            m = re.search(r'评分[：:]\s*(\d+)', readability_report)
            readability_score = max(0, min(100, int(m.group(1)))) if m else 70
        except Exception as e:
            readability_report = f"评估失败：{e}"
            readability_score = 0
        yield f"data: {json.dumps({'type':'stage','stage':'readability','status':'done','score':readability_score,'report':readability_report}, ensure_ascii=False)}\n\n"

        # --- Stage 2: Style Comparison ---
        style_score, style_report = None, ""
        has_style_ref = bool(style_skills or style_req or style_source)
        if has_style_ref:
            yield f"data: {json.dumps({'type':'stage','stage':'style','status':'running'}, ensure_ascii=False)}\n\n"
            ref_parts = []
            style_context = _writing_style_context(task)
            if style_context:
                ref_parts.append(style_context)
            if style_source:
                ref_parts.append(f"【参考原文节选】\n{style_source[:2000]}")
            if rag_text:
                ref_parts.append(f"【参考资料片段】\n{rag_text[:1500]}")
            try:
                prompt = _STYLE_COMPARE_PROMPT_TMPL.format(
                    style_ref="\n\n".join(ref_parts),
                    content=content[:6000],
                )
                resp = await client.aio.models.generate_content(
                    model=settings.generation_model,
                    contents=prompt,
                    config=gtypes.GenerateContentConfig(max_output_tokens=2048),
                )
                style_report = resp.text or ""
                m = re.search(r'总分[：:]\s*(\d+)', style_report)
                style_score = max(0, min(100, int(m.group(1)))) if m else 70
            except Exception as e:
                style_report = f"评估失败：{e}"
                style_score = 0
            yield f"data: {json.dumps({'type':'stage','stage':'style','status':'done','score':style_score,'report':style_report}, ensure_ascii=False)}\n\n"

        overall = ((readability_score + (style_score or 0)) // 2) if style_score is not None else readability_score
        # Section-scoped evaluations are not persisted as the task's evaluation history —
        # writing_evaluations / evaluations/latest represent the full-article evaluation only.
        if not section_id:
            try:
                await save_writing_evaluation(
                    task_id,
                    readability_score=readability_score,
                    readability_report=readability_report,
                    style_score=style_score or 0,
                    style_report=style_report,
                    overall_score=overall,
                )
            except Exception as e:
                logger.warning("保存评估结果失败: %s", e)

        yield f"data: {json.dumps({'type':'complete','overall_score':overall,'has_style':has_style_ref}, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen_eval(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@writing_router.get("/tasks/{task_id}/evaluations/latest")
async def get_evaluation_latest(task_id: str, user: dict = Depends(require_write_access)):
    await _ensure_task_owner(task_id, user["id"])
    ev = await get_latest_evaluation(task_id)
    if not ev:
        return {"found": False}
    return {"found": True, **_serialize_row(ev)}


@writing_router.get("/tasks/{task_id}/full_content")
async def get_full_content(task_id: str, user: dict = Depends(require_write_access)):
    """Assemble draft/confirmed section contents into a single document."""
    await _ensure_task_owner(task_id, user["id"])
    sections = await get_writing_sections(task_id)
    parts = []
    skipped_headings = []
    for s in sections:
        if s.get("content") and s.get("status") in ("draft", "confirmed"):
            parts.append(s["content"])
        else:
            skipped_headings.append(s["heading"])
    return {
        "content": "\n\n".join(parts),
        "section_count": len(parts),
        "skipped_headings": skipped_headings,
    }


@writing_router.get("/{task_id}", response_class=HTMLResponse)
async def writing_task_page(task_id: str, request: Request, user: dict = Depends(require_write_access)):
    if isinstance(user, RedirectResponse):
        return user
    if not await writing_task_owned_by(task_id, user["id"]):
        return RedirectResponse(url="/writing/")
    task = await get_writing_task(task_id, user["id"])
    return _templates.TemplateResponse(
        "writing.html",
        {
            "request": request, "task_id": task_id, "task": task, "user": user["username"],
            "can_write": bool(user["can_write"] or user["is_admin"]),
            "can_draw": bool(user["can_draw"] or user["is_admin"]),
            "can_map": bool(user["can_map"] or user["is_admin"]),
        },
    )
