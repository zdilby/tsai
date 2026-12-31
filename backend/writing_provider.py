"""Stream prose and style text. None tells the consumer to discard this attempt."""
import asyncio
import json

import httpx
from google.genai import types as gtypes

from settings import settings, client, logger
from backend.writing_limits import check_prompt, InputLimit


async def _codex_stream(prompt, system, tokens):
    if not (settings.codex_api_key and settings.codex_base_url and settings.codex_model):
        raise ValueError("Missing writing provider configuration")
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": prompt})
    body = {"model": settings.codex_model, "messages": messages, "stream": True,
            "reasoning_effort": settings.writing_reasoning_effort, "max_completion_tokens": tokens}
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15)) as hc:
        async with hc.stream("POST", settings.codex_base_url.rstrip("/") + "/chat/completions",
                             headers={"Authorization": f"Bearer {settings.codex_api_key}"}, json=body) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                obj = json.loads(data)
                if "error" in obj:
                    raise ValueError("Writing stream error")
                if not obj.get("choices"):
                    continue
                choice = obj["choices"][0]
                text = (choice.get("delta") or {}).get("content")
                if text:
                    yield text
                if choice.get("finish_reason"):
                    if choice["finish_reason"] != "stop":
                        raise ValueError("Incomplete writing stream")
                    return
    raise ValueError("Writing stream ended early")


async def _gemini_stream(prompt, system, tokens):
    stream = await client.aio.models.generate_content_stream(
        model=settings.generation_model, contents=prompt,
        config=gtypes.GenerateContentConfig(system_instruction=system or None, max_output_tokens=tokens))
    finished = False
    async for chunk in stream:
        candidates = getattr(chunk, "candidates", None)
        if candidates and candidates[0].finish_reason:
            if candidates[0].finish_reason != gtypes.FinishReason.STOP:
                raise ValueError("Incomplete Gemini response")
            finished = True
        if chunk.text:
            yield chunk.text
    if not finished:
        raise ValueError("Gemini stream ended early")


async def stream_writing(prompt, system="", *, style=False):
    check_prompt(prompt, system)
    primary = settings.writing_style_provider if style else settings.writing_generation_provider
    providers = [primary]
    if primary == "codex" and settings.writing_fallback_provider == "gemini":
        providers.append("gemini")
    for i, provider in enumerate(providers):
        sent = False
        try:
            stream = {"codex": _codex_stream, "gemini": _gemini_stream}[provider]
            timeout = (55 if style else 180) if provider == "codex" else (35 if style else 120)
            async with asyncio.timeout(timeout):
                nonempty = False
                async for chunk in stream(prompt, system, 4096 if style else 65536):
                    sent = True
                    nonempty |= bool(chunk.strip())
                    yield chunk
                if not nonempty:
                    raise ValueError("Empty writing response")
                return
        except InputLimit:
            raise
        except Exception as exc:
            logger.warning("写作流 %s 失败（%s）", provider, type(exc).__name__)
            if i + 1 == len(providers):
                raise
            if sent:
                yield None
