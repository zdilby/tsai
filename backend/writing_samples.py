"""Task-private style examples. The factual knowledge base never indexes these texts."""
import asyncio
import re

from fastapi import HTTPException
from pgvector.asyncpg import Vector, register_vector

from backend import db
from backend.rag import get_embedding, get_embeddings_batch
from backend.writing_limits import check, QUERY
from settings import settings, embed_client, logger


SCHEMA = [
    ("writing_tasks.style_library_version",
     "ALTER TABLE writing_tasks ADD COLUMN IF NOT EXISTS style_library_version BIGINT NOT NULL DEFAULT 0"),
    ("writing_style_sources", """
        CREATE TABLE IF NOT EXISTS writing_style_sources (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            task_id UUID NOT NULL REFERENCES writing_tasks(id) ON DELETE CASCADE,
            name TEXT NOT NULL, content TEXT NOT NULL, enabled BOOLEAN NOT NULL DEFAULT TRUE,
            status TEXT NOT NULL DEFAULT 'pending', job UUID NOT NULL DEFAULT gen_random_uuid(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )"""),
    ("writing_style_sources.task", "CREATE INDEX IF NOT EXISTS writing_style_task ON writing_style_sources(task_id)"),
    ("writing_style_chunks", f"""
        CREATE TABLE IF NOT EXISTS writing_style_chunks (
            source_id UUID NOT NULL REFERENCES writing_style_sources(id) ON DELETE CASCADE,
            position INT NOT NULL, content TEXT NOT NULL, scenes TEXT[] NOT NULL,
            embedding VECTOR({settings.embedding_dim}) NOT NULL, PRIMARY KEY(source_id, position)
        )"""),
]

SCENES = {
    "背景": "背景|局势|形势|格局|当时", "人物出场": "出身|生于|早年|家世|初登场",
    "动机": "动机|性格|心态|野心|意图", "政治斗争": "政变|夺权|谋反|争权|宫廷|权力",
    "军事": "战争|兵力|军队|出征|攻打|战役|战场|起兵|围城",
    "制度经济": "制度|经济|税|财政|科举|改革|田制|律令",
    "事件": "事件|经过|随后|次年|翌年|发生", "因果": "因为|原因|导致|由于|因此|为何",
    "评价": "评价|影响|意义|后世|功过|得失", "开篇": "开篇|开头|引言",
    "过渡": "过渡|衔接|承接|与此同时|然而", "收束": "收束|结尾|结语|综上|至此",
}


def scenes(text):
    return [name for name, pattern in SCENES.items() if re.search(pattern, text)]


def split_sample(text):
    # Make forward progress even on a single enormous paragraph.
    start = 0
    while start < len(text):
        end = min(len(text), start + 900)
        if end < len(text):
            for sep in ("\n#", "\n\n", "\n", "。"):
                boundary = text.rfind(sep, start + 600, end)
                if boundary >= 0:
                    end = boundary + 1
                    break
        part = text[start:end].strip()
        if part:
            tags = scenes(part)
            if not start:
                tags.append("开篇")
            if end == len(text):
                tags.append("收束")
            yield part, sorted(set(tags))
        if end == len(text):
            break
        start = end - 100


async def invalidate(task_id):
    # The same transaction changes both sample visibility and the handbook revision.
    await db.database.execute("""UPDATE writing_tasks SET style_library_version=style_library_version+1,
        style_skills='', style_skills_updated_at=NULL, updated_at=NOW() WHERE id=:tid""", {"tid": task_id})


async def mark_failed(source_id, job):
    await db.database.execute("""UPDATE writing_style_sources SET status='failed', updated_at=NOW()
        WHERE id=:sid AND job=:job AND status='pending'""", {"sid": source_id, "job": job})


async def enqueue(source_id, job):
    from backend.tasks import index_writing_sample
    try:
        await asyncio.to_thread(index_writing_sample.apply_async, args=[str(source_id), str(job)],
                                queue="tsai", retry=False)
    except Exception as exc:
        logger.warning("风格范文排队失败 (%s)", type(exc).__name__)
        await mark_failed(source_id, job)
        return False
    return True


async def index_sample(source_id, job):
    params = {"sid": source_id, "job": job}
    sql = """SELECT task_id, content, enabled FROM writing_style_sources
             WHERE id=:sid AND job=:job AND status='pending'"""
    row = await db.database.fetch_one(sql, params)
    if not row:
        return
    try:
        parts = list(split_sample(row["content"]))
        inputs = ["、".join(tags) + "\n" + text for text, tags in parts]
        # 12 snippets per embedding request, never a whole book.
        async with asyncio.timeout(480):
            embeddings = await get_embeddings_batch(embed_client, inputs, batch_size=12, max_retries=3)
        if not parts or len(embeddings) != len(parts):
            raise ValueError("Incomplete style embeddings")
        async with db.database.transaction():
            current = await db.database.fetch_one(sql + " FOR UPDATE", params)
            if not current:
                return
            async with db.database.connection() as conn:
                raw = conn.raw_connection
                await register_vector(raw)
                await raw.executemany("""INSERT INTO writing_style_chunks
                    (source_id, position, content, scenes, embedding) VALUES ($1,$2,$3,$4,$5)""",
                    [(source_id, i, text, tags, Vector(embeddings[i])) for i, (text, tags) in enumerate(parts)])
            await db.database.execute("""UPDATE writing_style_sources SET status='ready', updated_at=NOW()
                WHERE id=:sid AND job=:job""", params)
            if current["enabled"]:
                await invalidate(current["task_id"])
    except Exception as exc:
        logger.warning("范文索引失败 (%s)", type(exc).__name__)
        await mark_failed(source_id, job)


async def active_sources(task):
    if not task.get("style_library_version"):
        return []
    return await db.database.fetch_all("""SELECT s.id FROM writing_style_sources s
        JOIN writing_tasks t ON t.id=s.task_id WHERE t.id=:tid AND t.user_id=:uid
        AND s.enabled AND s.status='ready' ORDER BY s.created_at DESC""",
        {"tid": task["id"], "uid": task["user_id"]})


async def distillation_examples(task):
    """Spread the budget across sources and across the beginning, middle and end."""
    sources = await active_sources(task)
    if not sources:
        return ""
    width = 6000 // len(sources) // 3
    rows = await db.database.fetch_all("""SELECT LEFT(s.content,:n) AS opening,
        SUBSTRING(s.content FROM GREATEST(1,(length(s.content)-:n)/2) FOR :n) AS middle,
        RIGHT(s.content,:n) AS ending FROM writing_style_sources s JOIN writing_tasks t ON t.id=s.task_id
        WHERE t.id=:tid AND t.user_id=:uid AND s.enabled AND s.status='ready' ORDER BY s.created_at DESC""",
        {"tid": task["id"], "uid": task["user_id"], "n": width})
    return "\n…\n".join(dict.fromkeys(part for row in rows for part in dict(row).values()))[:6200]


async def retrieve(task, query):
    if not await active_sources(task):
        return ""
    tags = scenes(query)
    lookup = check("风格检索词", "、".join(tags) + "\n" + query, QUERY)
    try:
        async with asyncio.timeout(12):
            embedding = await get_embedding(embed_client, lookup)
    except Exception as exc:
        logger.warning("风格范文检索失败 (%s)", type(exc).__name__)
        raise HTTPException(503, "风格范文检索暂不可用，请稍后重试或停用范文")
    async with db.database.connection() as conn:
        raw = conn.raw_connection
        await register_vector(raw)
        rows = await raw.fetch("""SELECT c.content FROM writing_style_chunks c
            JOIN writing_style_sources s ON s.id=c.source_id JOIN writing_tasks t ON t.id=s.task_id
            WHERE t.id=$1 AND t.user_id=$2 AND s.enabled AND s.status='ready'
            ORDER BY (c.embedding <=> $3) - CASE WHEN c.scenes && $4::text[] THEN 0.15 ELSE 0 END,
                     c.source_id, c.position LIMIT 5""", task["id"], task["user_id"], Vector(embedding), tags)
    return "\n…\n".join(dict.fromkeys(row["content"] for row in rows))[:4000]
