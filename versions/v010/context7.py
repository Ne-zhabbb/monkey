"""Context7: документация библиотек через MCP-сервер @upstash/context7-mcp (npx).

Синхронная обёртка: asyncio.run(...) с общим таймаутом config.CONTEXT7_TIMEOUT_SEC.
Шаги: initialize → resolve-library-id (id библиотеки) → query-docs (документация).
Имена инструментов и аргументов берутся из list_tools() (схема MCP), поэтому
обёртка переживает переименования вроде get-library-docs → query-docs.
Любая ошибка/таймаут — строка "ERROR: ...", исключений наружу нет.
Ответ обрезается до config.CONTEXT7_MAX_CHARS.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil

import config

ERROR_PREFIX = "ERROR: "


def _err(msg: str) -> str:
    return f"{ERROR_PREFIX}{msg}"


def _resolve_npx() -> str | None:
    """Полный путь к npx (на Windows — npx.cmd): stdio_client не ищет по PATHEXT."""
    if not config.CONTEXT7_CMD:
        return None
    exe = config.CONTEXT7_CMD[0]
    for name in (exe, exe + ".cmd", exe + ".exe", exe + ".bat"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _schema_props(tool) -> dict:
    """properties из inputSchema инструмента MCP (или {})."""
    schema = getattr(tool, "inputSchema", None)
    if not isinstance(schema, dict):
        return {}
    props = schema.get("properties")
    return props if isinstance(props, dict) else {}


def _result_text(result) -> str:
    """Текст из CallToolResult: склеиваем .content[*].text."""
    parts: list[str] = []
    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if text is None and isinstance(item, dict):
            text = item.get("text")
        if text:
            parts.append(str(text))
    return "\n".join(parts).strip()


def _pick_tool(tools_list, exact: tuple[str, ...], contains: str):
    """Найти инструмент MCP по точному имени, иначе по подстроке в имени."""
    by_name = {getattr(t, "name", ""): t for t in (tools_list or [])}
    for candidate in exact:
        if candidate in by_name:
            return by_name[candidate]
    for name, tool in by_name.items():
        if contains in name.lower():
            return tool
    return None


_LIB_ID_LINE = re.compile(r"Context7-compatible library ID:\s*(/[^\s|]+)", re.IGNORECASE)
_LIB_ID_ANY = re.compile(r"(?<![\w/])/[A-Za-z0-9][\w.\-]*(?:/[A-Za-z0-9][\w.\-]*)+")


def _extract_library_id(text: str) -> str | None:
    """Достать id вида /upstash/context7 из ответа resolve-library-id."""
    match = _LIB_ID_LINE.search(text or "")
    if match:
        return match.group(1).rstrip(".,);:")
    match = _LIB_ID_ANY.search(text or "")
    if match:
        return match.group(0).rstrip(".,);:")
    return None


def _clip(text: str, limit: int) -> str:
    """Обрезать текст до limit символов с пометкой."""
    if len(text) <= limit:
        return text
    note = "\n... [обрезано до CONTEXT7_MAX_CHARS]"
    return text[: max(0, limit - len(note))].rstrip() + note


async def _run(library: str, question: str) -> str:
    """initialize → list_tools → resolve-library-id → query-docs. Возвращает текст."""
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except Exception as exc:
        return _err(f"use_context7: пакет mcp недоступен ({type(exc).__name__}: {exc})")
    npx = _resolve_npx()
    if not npx:
        return _err("use_context7: npx не найден в PATH (нужен Node.js для context7-mcp)")
    params = StdioServerParameters(
        command=npx,
        args=list(config.CONTEXT7_CMD[1:]),
        env=dict(os.environ),
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            listed = await session.list_tools()
            tools_list = list(getattr(listed, "tools", None) or [])
            if not tools_list:
                return _err("use_context7: context7-mcp не отдал список инструментов")
            lib_id = library if library.startswith("/") else None
            if lib_id is None:
                resolve_tool = _pick_tool(tools_list, ("resolve-library-id",), "resolve")
                if resolve_tool is None:
                    names = ", ".join(str(getattr(t, "name", "?")) for t in tools_list)
                    return _err(f"use_context7: нет resolve-library-id (есть: {names})")
                props = _schema_props(resolve_tool)
                name_key = next(
                    (k for k in ("libraryName", "library_name", "library", "name") if k in props),
                    "libraryName",
                )
                q_key = next((k for k in ("query", "question", "task") if k in props), "query")
                args = {name_key: library, q_key: question}
                result = await session.call_tool(getattr(resolve_tool, "name"), args)
                text = _result_text(result)
                if getattr(result, "isError", False):
                    return _err(f"use_context7: resolve-library-id: {text[:500] or 'ошибка без текста'}")
                lib_id = _extract_library_id(text)
                if not lib_id:
                    return _err(
                        f"use_context7: не нашёл id библиотеки «{library}» в ответе context7: "
                        f"{' '.join(text.split())[:300]}"
                    )
            docs_tool = _pick_tool(tools_list, ("query-docs", "get-library-docs"), "docs")
            if docs_tool is None:
                names = ", ".join(str(getattr(t, "name", "?")) for t in tools_list)
                return _err(f"use_context7: нет query-docs/get-library-docs (есть: {names})")
            props = _schema_props(docs_tool)
            id_key = next(
                (
                    k
                    for k in ("libraryId", "context7CompatibleLibraryID", "libraryID", "library_id", "id")
                    if k in props
                ),
                "libraryId",
            )
            q_key = next((k for k in ("query", "topic", "question") if k in props), "query")
            args = {id_key: lib_id, q_key: question}
            result = await session.call_tool(getattr(docs_tool, "name"), args)
            text = _result_text(result)
            docs_name = str(getattr(docs_tool, "name", "query-docs"))
            if getattr(result, "isError", False):
                return _err(f"use_context7: {docs_name}: {text[:500] or 'ошибка без текста'}")
            if not text:
                return _err(f"use_context7: {docs_name} вернул пустой ответ по {lib_id}")
            header = f"ok: context7 {lib_id} ({docs_name})\n\n"
            return _clip(header + text, config.CONTEXT7_MAX_CHARS)


def use_context7(library: str, question: str = "") -> str:
    """Документация библиотеки через Context7: resolve-library-id → query-docs.

    library — имя библиотеки («fastapi») или готовый id («/fastapi/fastapi»);
    question — что именно нужно (по умолчанию — установка и основной API).
    Возвращает текст не длиннее config.CONTEXT7_MAX_CHARS или строку «ERROR: ...».
    """
    try:
        lib = " ".join(str(library or "").split())
        if not lib:
            return _err("use_context7: пустое имя библиотеки")
        q = " ".join(str(question or "").split()) or f"Установка и основной API библиотеки {lib}"
        try:
            coro = _run(lib, q)
            return asyncio.run(asyncio.wait_for(coro, timeout=config.CONTEXT7_TIMEOUT_SEC))
        except asyncio.TimeoutError:
            return _err(
                f"use_context7: таймаут {config.CONTEXT7_TIMEOUT_SEC}s — context7-mcp не ответил "
                "(первый запуск npx скачивает пакет; повтори позже)"
            )
    except Exception as exc:
        return _err(f"use_context7: {type(exc).__name__}: {exc}")


__all__ = ["ERROR_PREFIX", "use_context7"]
