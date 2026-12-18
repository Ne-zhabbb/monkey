"""Веб-инструменты агента: поиск через SearXNG и загрузка страниц по allowlist.

Правила:
- searxng_search: локальный SearXNG; если недоступен — строка config.SEARXNG_UNCONFIGURED;
- fetch_url: домен сверяется с config.ALLOWED_DOMAINS до запроса и на каждом редиректе;
- страница читается потоково с лимитом config.FETCH_MAX_BYTES;
- сырой HTML кладётся в state/quarantine/<sha256>.html (пишет только web.py, в обход
  check_writable: агенту quarantine закрыт и на чтение, и на запись);
- модель-архивариус делает краткое содержание (config.FETCH_SUMMARY_PROMPT),
  вход обрезан до config.FETCH_MAX_TEXT_CHARS;
- итог — markdown-файл workspace/inbox/fetched_YYYYMMDD_HHMM.md;
- агенту возвращается путь к файлу и первые 500 символов краткого содержания;
- сырой HTML агенту не возвращается никогда.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

import config
from core import tools

ERROR_PREFIX = tools.ERROR_PREFIX

MAX_REDIRECTS = 5                # сколько редиректов проходим вручную
SUMMARY_RETURN_CHARS = 500       # сколько символов краткого содержания отдаём агенту
FALLBACK_SUMMARY_CHARS = 1500    # сколько текста отдаём, если архивариус недоступен
ARCHIVIST_NUM_CTX = 16384        # контекст архивариуса под длинные страницы
_CHUNK_SIZE = 65536


def _err(msg: str) -> str:
    return f"{ERROR_PREFIX}{msg}"


def _session() -> requests.Session:
    """Сессия без системных прокси (trust_env=False: localhost и внешние — напрямую)."""
    session = requests.Session()
    session.trust_env = False
    session.headers.update(
        {"User-Agent": config.USER_AGENT, "Accept-Language": "ru,en;q=0.8"}
    )
    return session


# --- allowlist ---

def _host_allowed(host: str) -> bool:
    """Домен или его поддомен в config.ALLOWED_DOMAINS (host == domain или *.domain)."""
    host = (host or "").lower().strip(".")
    if not host:
        return False
    for domain in config.ALLOWED_DOMAINS:
        d = domain.lower().strip(".")
        if host == d or host.endswith("." + d):
            return True
    return False


def _check_url(url: str) -> tuple[str | None, str]:
    """Проверить URL до запроса.

    Возвращает (нормализованный_url, "ok") или (None, причина_отказа).
    Разрешены только http/https, порт по умолчанию (80/443), без логина/пароля,
    домен — из config.ALLOWED_DOMAINS.
    """
    raw = " ".join(str(url or "").split())
    if not raw:
        return None, "пустой URL"
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        return None, f"некорректный URL: {exc}"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, f"разрешены только http/https: {raw[:80]}"
    if parts.username or parts.password:
        return None, "URL с логином/паролем запрещён"
    host = (parts.hostname or "").lower()
    if not host:
        return None, f"в URL нет домена: {raw[:80]}"
    try:
        port = parts.port
    except ValueError:
        return None, "некорректный порт в URL"
    if port not in (None, 80, 443):
        return None, f"порт {port} запрещён (только 80/443)"
    if not _host_allowed(host):
        return None, f"домен {host} не в allowlist (config.ALLOWED_DOMAINS)"
    rebuilt = f"{scheme}://{parts.netloc}{parts.path or '/'}"
    if parts.query:
        rebuilt += f"?{parts.query}"
    return rebuilt, "ok"


# --- поиск (SearXNG) ---

def searxng_search(query: str, max_results: int | None = None) -> str:
    """Поиск в интернете через локальный SearXNG (JSON API).

    SearXNG не поднят/не отвечает — возвращаем ровно config.SEARXNG_UNCONFIGURED
    (агент понимает, что поиск недоступен, и идёт другим путём).
    """
    try:
        q = " ".join(str(query or "").split())
        if not q:
            return _err("searxng_search: пустой запрос")
        limit = int(max_results or config.SEARXNG_MAX_RESULTS)
        limit = max(1, min(limit, config.SEARXNG_MAX_RESULTS * 2))
        session = _session()
        try:
            resp = session.get(
                config.SEARXNG_URL,
                params={"q": q, "format": "json"},
                timeout=config.SEARXNG_TIMEOUT_SEC,
            )
        except Exception:
            return config.SEARXNG_UNCONFIGURED
        finally:
            session.close()
        if resp.status_code != 200:
            return config.SEARXNG_UNCONFIGURED
        try:
            data = resp.json()
        except ValueError:
            return config.SEARXNG_UNCONFIGURED
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            return f"по запросу «{q}» SearXNG ничего не нашёл"
        lines = [f"ok: SearXNG, запрос «{q}», показано до {limit} результатов:"]
        shown = 0
        for item in results:
            if shown >= limit:
                break
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            shown += 1
            title = " ".join(str(item.get("title") or "").split()) or "(без названия)"
            snippet = " ".join(str(item.get("content") or "").split())[:240]
            lines.append(f"{shown}. {title} — {url}")
            if snippet:
                lines.append(f"   {snippet}")
        if shown == 0:
            return f"по запросу «{q}» SearXNG не вернул ссылок"
        lines.append(
            "Скачать страницу: fetch_url(url) — только домены из allowlist; "
            "остальные ссылки доступны лишь как справочные."
        )
        return "\n".join(lines)
    except Exception as exc:
        return _err(f"searxng_search: {type(exc).__name__}: {exc}")


# --- извлечение текста из HTML ---

class _TextExtractor(HTMLParser):
    """Достаёт <title> и видимый текст; script/style/noscript/svg/template — выкидывает."""

    _SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}
    _BLOCK = {
        "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table", "section",
        "article", "header", "footer", "nav", "aside", "blockquote", "pre",
        "h1", "h2", "h3", "h4", "h5", "h6", "hr", "main", "figure", "figcaption",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in self._SKIP:
            self._skip_depth += 1
            return
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag.lower() in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in self._SKIP:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._skip_depth > 0:
            return
        self._parts.append(data)

    def title(self) -> str:
        return " ".join("".join(self._title_parts).split())

    def text(self) -> str:
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _html_to_text(html: str) -> tuple[str, str]:
    """(title, plain_text) из HTML-строки. Никогда не бросает исключений."""
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass
    return parser.title(), parser.text()


def _decode(raw: bytes, charset_hint: str | None) -> str:
    """Декодировать байты: подсказка из Content-Type, иначе utf-8 -> cp1251 -> latin-1."""
    candidates: list[str] = []
    if charset_hint:
        candidates.append(charset_hint)
    candidates += ["utf-8", "cp1251", "latin-1"]
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _charset_from_ctype(ctype_full: str) -> str | None:
    match = re.search(r"charset\s*=\s*[\"']?([\w\-]+)", ctype_full or "", re.IGNORECASE)
    return match.group(1) if match else None


# --- загрузка страницы и карантин ---

def _download(session: requests.Session, url: str):
    """Скачать страницу: редиректы вручную (проверка домена на каждом шаге),
    потоково до config.FETCH_MAX_BYTES.

    Возвращает (final_url, raw_bytes, ctype, charset_hint, truncated) или строку-ошибку.
    """
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        try:
            resp = session.get(
                current,
                allow_redirects=False,
                stream=True,
                timeout=config.FETCH_TIMEOUT_SEC,
            )
        except requests.RequestException as exc:
            return f"ошибка загрузки {current[:120]}: {type(exc).__name__}: {exc}"
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    return f"редирект HTTP {resp.status_code} без Location от {current[:120]}"
                nxt = urljoin(current, location)
                clean, why = _check_url(nxt)
                if clean is None:
                    return f"редирект отклонён: {why}"
                current = clean
                continue
            if resp.status_code != 200:
                return f"HTTP {resp.status_code} от {current[:120]}"
            ctype_full = (resp.headers.get("Content-Type") or "").strip()
            ctype = ctype_full.split(";")[0].strip().lower() or "application/octet-stream"
            allowed_text = ctype.startswith("text/") or ctype in (
                "application/xhtml+xml",
                "application/xml",
            )
            if not allowed_text:
                return f"тип содержимого {ctype} не поддерживается (нужен текст/HTML)"
            chunks: list[bytes] = []
            total = 0
            truncated = False
            for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
                if not chunk:
                    continue
                if total + len(chunk) > config.FETCH_MAX_BYTES:
                    chunks.append(chunk[: config.FETCH_MAX_BYTES - total])
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
            return current, raw, ctype, _charset_from_ctype(ctype_full), truncated
        finally:
            resp.close()
    return f"слишком много редиректов (больше {MAX_REDIRECTS})"


def _save_quarantine(sha: str, raw: bytes) -> str:
    """Сырой HTML в state/quarantine/<sha256>.html.

    Пишем напрямую, в обход check_writable: quarantine — зона только web.py.
    """
    target = config.QUARANTINE_DIR / f"{sha}.html"
    try:
        config.QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(raw)
            _prune_quarantine()
    except OSError:
        pass
    return f"state/quarantine/{target.name}"


def _prune_quarantine() -> None:
    """Оставляем в карантине только config.QUARANTINE_KEEP_FILES самых свежих файлов."""
    try:
        files = sorted(
            (p for p in config.QUARANTINE_DIR.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for old in files[config.QUARANTINE_KEEP_FILES:]:
        try:
            old.unlink()
        except OSError:
            pass


# --- архивариус и inbox ---

def _fallback_summary(text: str, reason: str) -> str:
    """Замена краткого содержания, если архивариус недоступен."""
    return (
        f"(краткое содержание не сделано — архивариус недоступен: {reason})\n\n"
        f"{text[:FALLBACK_SUMMARY_CHARS]}"
    )


def _summarize(title: str, url: str, text: str) -> str:
    """Краткое содержание страницы моделью-архивариусом (Ollama /api/chat).

    text уже обрезан до config.FETCH_MAX_TEXT_CHARS. При любой проблеме —
    первые FALLBACK_SUMMARY_CHARS символов текста с пометкой.
    """
    payload = {
        "model": config.ARCHIVIST_MODEL,
        "messages": [
            {"role": "system", "content": config.FETCH_SUMMARY_PROMPT},
            {
                "role": "user",
                "content": f"Заголовок: {title or '(нет)'}\nURL: {url}\n\nТекст:\n{text}",
            },
        ],
        "stream": False,
        "options": {"temperature": 0.2, "num_ctx": ARCHIVIST_NUM_CTX},
    }
    session = _session()
    try:
        resp = session.post(
            config.OLLAMA_URL.rstrip("/") + "/api/chat",
            json=payload,
            timeout=config.OLLAMA_TIMEOUT_SEC,
        )
        if resp.status_code != 200:
            return _fallback_summary(text, f"ollama HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            return _fallback_summary(text, "ollama вернула не-JSON")
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and content.strip():
            return content.strip()
        return _fallback_summary(text, "пустой ответ модели")
    except Exception as exc:
        return _fallback_summary(text, f"{type(exc).__name__}: {exc}")
    finally:
        session.close()


def _inbox_path(when: _dt.datetime, sha: str) -> Path:
    """workspace/inbox/fetched_YYYYMMDD_HHMM.md; при совпадении минуты — суффикс _2, _3..."""
    base = config.INBOX_DIR / f"fetched_{when.strftime('%Y%m%d_%H%M')}.md"
    if not base.exists():
        return base
    for i in range(2, 100):
        candidate = base.with_name(f"{base.stem}_{i}.md")
        if not candidate.exists():
            return candidate
    return base.with_name(f"{base.stem}_{sha[:8]}.md")


# --- инструмент агента ---

def fetch_url(url: str) -> str:
    """Скачать страницу из allowlist, суммировать и положить в workspace/inbox/.

    Возвращает путь к workspace/inbox/fetched_*.md и первые SUMMARY_RETURN_CHARS
    символов краткого содержания. Сырой HTML агенту не отдаётся никогда.
    """
    try:
        clean, why = _check_url(url)
        if clean is None:
            return _err(f"fetch_url: {why}")
        session = _session()
        try:
            downloaded = _download(session, clean)
        finally:
            session.close()
        if isinstance(downloaded, str):
            return _err(f"fetch_url: {downloaded}")
        final_url, raw, ctype, charset, truncated = downloaded
        if not raw:
            return _err("fetch_url: страница пустая (0 байт)")
        sha = hashlib.sha256(raw).hexdigest()
        quarantine_rel = _save_quarantine(sha, raw)
        decoded = _decode(raw, charset)
        if ctype in ("text/html", "application/xhtml+xml"):
            title, plain = _html_to_text(decoded)
        else:
            title = ""
            plain = "\n".join(line.strip() for line in decoded.splitlines() if line.strip())
        if not plain.strip():
            plain = "(видимого текста не извлечено)"
        text_for_summary = plain[: config.FETCH_MAX_TEXT_CHARS]
        summary = _summarize(title, final_url, text_for_summary).strip()
        now = _dt.datetime.now()
        inbox = _inbox_path(now, sha)
        rel_inbox = f"workspace/inbox/{inbox.name}"
        notes: list[str] = []
        if truncated:
            notes.append(f"страница обрезана на {config.FETCH_MAX_BYTES} байтах")
        if len(plain) > len(text_for_summary):
            notes.append(
                f"архивариус получил первые {len(text_for_summary)} из {len(plain)} символов"
            )
        body = (
            f"# {title or 'Без названия'}\n\n"
            f"- URL: {final_url}\n"
            f"- Домен: {urlsplit(final_url).hostname or ''}\n"
            f"- Загружено: {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- Сырой HTML (карантин, агенту не читается): {quarantine_rel}\n"
            f"- Символов текста: {len(plain)}\n"
            + (f"- Примечания: {'; '.join(notes)}\n" if notes else "")
            + "\n## Краткое содержание\n\n"
            + summary
            + "\n"
        )
        res = tools.write_file(rel_inbox, body)
        if res.startswith(ERROR_PREFIX):
            return _err(f"fetch_url: не удалось сохранить {rel_inbox}: {res}")
        head = summary[:SUMMARY_RETURN_CHARS]
        tail = ""
        if len(summary) > SUMMARY_RETURN_CHARS:
            tail = f"\n... [краткое содержание обрезано; полностью — в {rel_inbox}]"
        return f"ok: сохранено в {rel_inbox}\nURL: {final_url}\n\n{head}{tail}"
    except Exception as exc:
        return _err(f"fetch_url: {type(exc).__name__}: {exc}")


__all__ = ["ERROR_PREFIX", "searxng_search", "fetch_url"]
