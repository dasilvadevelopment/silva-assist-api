"""Web tools: search through the self-hosted SearXNG and read a page."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import get_settings
from app.services.tools import Tool, ToolContext, ToolError, obj, register

USER_AGENT = "Silva/1.0 (personal assistant)"


async def searxng_search(query: str, limit: int) -> list[dict[str, str]]:
    settings = get_settings()
    url = f"{settings.searxng_url.rstrip('/')}/search"
    try:
        async with httpx.AsyncClient(
            timeout=settings.web_timeout, headers={"User-Agent": USER_AGENT}
        ) as client:
            response = await client.get(url, params={"q": query, "format": "json"})
    except httpx.HTTPError as exc:
        raise ToolError(f"Web search is unreachable ({exc})") from exc
    if response.status_code == 403:
        raise ToolError(
            "Web search refused JSON output: enable it in SearXNG's settings.yml "
            "(search.formats must include json)"
        )
    if response.status_code >= 400:
        raise ToolError(f"Web search failed ({response.status_code})")
    try:
        results = response.json().get("results", [])
    except ValueError as exc:
        raise ToolError("Web search returned no JSON (is format=json enabled?)") from exc
    found = []
    for item in results:
        url_value = str(item.get("url") or "")
        if not url_value:
            continue
        found.append(
            {
                "title": " ".join(str(item.get("title") or url_value).split()),
                "url": url_value,
                "snippet": " ".join(str(item.get("content") or "").split())[:400],
            }
        )
        if len(found) >= limit:
            break
    return found


class _TextExtractor(HTMLParser):
    """Readable text from HTML: skips scripts, styles and page chrome."""

    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    """``(title, text)`` of an HTML page, whitespace collapsed per line."""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).split("\n")]
    text = "\n".join(line for line in lines if line)
    return " ".join(parser.title.split()), re.sub(r"\n{3,}", "\n\n", text)


async def fetch_text(url: str) -> dict[str, str]:
    settings = get_settings()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ToolError("Only http(s) URLs can be fetched")
    try:
        async with httpx.AsyncClient(
            timeout=settings.web_timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        raise ToolError(f"Could not fetch the page ({exc})") from exc
    if response.status_code >= 400:
        raise ToolError(f"The page answered {response.status_code}")
    content_type = response.headers.get("content-type", "")
    if "html" in content_type:
        title, text = html_to_text(response.text)
    elif content_type.startswith("text/") or "json" in content_type:
        title, text = "", response.text
    else:
        raise ToolError(f"Not a text page ({content_type or 'unknown type'})")
    limit = settings.web_fetch_max_chars
    truncated = len(text) > limit
    return {
        "url": str(response.url),
        "title": title,
        "text": text[:limit] + ("\n[… truncated]" if truncated else ""),
    }


# --- tools --------------------------------------------------------------------


async def _web_search(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query is required")
    results = await searxng_search(query, get_settings().web_search_results)
    for item in results:
        ctx.state.add_source({"type": "web", "title": item["title"], "url": item["url"]})
    if not results:
        return {"results": [], "note": "No web results."}
    return {"results": results}


async def _fetch_page(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    page = await fetch_text(str(args.get("url") or "").strip())
    ctx.state.add_source({"type": "web", "title": page["title"] or page["url"], "url": page["url"]})
    return page


register(
    Tool(
        name="web_search",
        description=(
            "Search the web for current or public information (news, opening hours, "
            "prices, facts you are unsure about). Cite the URLs you use."
        ),
        parameters=obj({"query": {"type": "string"}}, ["query"]),
        run=_web_search,
        label="Searching the web…",
    )
)

register(
    Tool(
        name="fetch_page",
        description="Read the text of a web page (e.g. a result from web_search).",
        parameters=obj({"url": {"type": "string"}}, ["url"]),
        run=_fetch_page,
        label="Reading the page…",
    )
)
