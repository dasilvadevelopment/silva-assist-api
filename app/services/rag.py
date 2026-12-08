"""Retrieval-augmented chat helpers: query rewriting and context building.

Kept separate from the route so the prompts and heuristics can be unit
tested without a server or database.
"""

from __future__ import annotations

import logging

from app.core.llm import LLMUpstreamError, chat_completion
from app.schemas.files import FileStats, SearchHit

logger = logging.getLogger(__name__)

REWRITE_SYSTEM_PROMPT = """\
You rewrite a user message into a short, standalone search query for \
retrieval over the user's own uploaded documents (bills, receipts, \
invoices, manuals, photos). The documents are mostly Dutch, sometimes \
English; write the query in the language the user used.

Rules:
- Use the conversation history to resolve references ("that bill", \
"it", "last month") into explicit search terms.
- Output ONLY the search query — no quotes, no explanation, no answer.
- Keep it under 30 words.
"""

# Keywords that mark a question as being about totals/amounts, which the
# structured columns answer better than chunk retrieval (English + Dutch).
STATS_KEYWORDS = (
    "how much",
    "how many",
    "total",
    "spend",
    "spent",
    "spending",
    "cost",
    "amount",
    "average",
    "sum",
    "budget",
    "hoeveel",
    "totaal",
    "besteed",
    "kost",
    "kosten",
    "gemiddeld",
    "bedrag",
)

# History kept for the rewrite call, and how much of each turn is used.
MAX_HISTORY_MESSAGES = 6
MAX_HISTORY_CHARS = 300
# The context reuses the search snippet length; keep them in sync.
MAX_SNIPPET_CHARS = 800


def wants_stats(query: str) -> bool:
    """True when the query is about totals/amounts (structured columns)."""
    lowered = query.lower()
    return any(keyword in lowered for keyword in STATS_KEYWORDS)


async def rewrite_query(messages: list[dict], *, model: str) -> str:
    """Rewrite the latest user message into a standalone search query.

    Short, non-streaming LLM call. Any upstream failure falls back to the
    original message: retrieval still works, just without disambiguation.
    """
    latest = ""
    latest_index = -1
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            latest = message["content"].strip()
            latest_index = index
            break
    if not latest:
        return latest

    history = [
        message
        for message in messages[:latest_index]
        if message.get("role") in ("user", "assistant")
    ][-MAX_HISTORY_MESSAGES:]
    transcript = "\n".join(
        f"{message['role']}: {str(message['content'])[:MAX_HISTORY_CHARS]}"
        for message in history
    )
    user_prompt = (
        (f"Conversation so far:\n{transcript}\n\n" if transcript else "")
        + "Rewrite this latest user message as a standalone search query:\n"
        + latest
    )

    try:
        rewritten = await chat_completion(
            [
                {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            model=model,
        )
    except LLMUpstreamError as exc:
        logger.warning("Query rewrite failed (%s); using the original message", exc)
        return latest

    rewritten = rewritten.strip().strip('"\'')
    return rewritten or latest


def build_rag_context(
    hits: list[SearchHit], stats: FileStats | None
) -> tuple[str, list[dict]]:
    """Build the RAG system-message context and the SSE sources payload.

    Returns ``(context, sources)``: numbered excerpts with instructions to
    cite them, plus the structured source list sent to the client as the
    final ``event: sources`` frame.
    """
    sources = [hit.model_dump(mode="json") for hit in hits]

    if not hits and stats is None:
        return (
            "The user asked about their uploaded files, but the search found "
            "nothing relevant. Tell them that no matching documents were found.",
            sources,
        )

    lines: list[str] = []
    if hits:
        lines.append("Relevant excerpts from the user's uploaded files:")
        lines.append("")
        for number, hit in enumerate(hits, start=1):
            facts = [hit.merchant, hit.category, hit.city]
            if hit.document_date:
                facts.append(hit.document_date.isoformat())
            if hit.total_amount is not None:
                facts.append(f"total {hit.total_amount} {hit.currency or ''}".strip())
            where = " — ".join(str(fact) for fact in facts if fact)
            lines.append(
                f"[{number}] File {hit.file_id}" + (f" ({where})" if where else "") + ":"
            )
            lines.append(hit.snippet[:MAX_SNIPPET_CHARS])
            lines.append("")

    if stats is not None:
        if lines:
            lines.append("")
        lines.append(
            "Aggregated amounts from the user's files (use these for "
            "questions about totals):"
        )
        overall = f"- overall: {stats.overall_count} files"
        if stats.overall_total is not None:
            overall += f", total {stats.overall_total}"
        lines.append(overall)
        for label, groups in (
            ("category", stats.by_category),
            ("city", stats.by_city),
            ("month", stats.by_month),
        ):
            for group in groups:
                line = f"- {label} {group.value}: {group.count} files"
                if group.total_amount is not None:
                    line += f", total {group.total_amount}"
                lines.append(line)

    lines.append("")
    lines.append(
        "Answer the user's question using ONLY the sources above. Cite them "
        "as [1], [2], ... If the answer is not in the sources, say so — "
        "do not guess."
    )
    return "\n".join(lines), sources