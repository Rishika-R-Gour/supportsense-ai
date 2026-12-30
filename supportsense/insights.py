"""Deterministic ticket analytics with ticket citations.

Counts and rankings are computed from the stored tickets. A language model is
never asked to produce these numbers.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from app.chat import TOPIC_ALIASES
from supportsense.retrieval import KnowledgeDocument, content_stems, stem, text_stems

SEGMENTS = ["Enterprise", "Mid-Market", "SMB", "Startup"]
PRIORITIES = ["Critical", "High", "Medium", "Low"]

_COUNT = re.compile(r"\bhow many\b|\bnumber of\b|\bcount\b", re.IGNORECASE)
_RANKING = re.compile(
    r"\b(?:top|most|biggest|main|common|themes?|trends?)\b|\bfix (?:next|first)\b",
    re.IGNORECASE,
)
_UNHAPPY = re.compile(
    r"\b(?:angry|upset|frustrated|unhappy|dissatisfied|low[- ]csat)\b",
    re.IGNORECASE,
)
# Words that shape the question but do not describe ticket content.
_GENERIC = {
    stem(word)
    for word in (
        "ticket tickets customer customers issue issues problem problems theme themes "
        "trend trends top most biggest main common many number count priority segment "
        "account accounts mention mentions mentioning about related reporting reported "
        "report complain complaint complained complaining complaints raised ask asking "
        "angry upset frustrated unhappy dissatisfied csat low high medium critical "
        "enterprise mid market smb startup product fix next first team support affect "
        "affecting affected see seeing list give tell find open those them right now"
    ).split()
}


@dataclass(frozen=True)
class TicketInsight:
    answer: str
    citations: list[str]


def question_filters(text: str) -> dict[str, str]:
    filters: dict[str, str] = {}
    without_csat = re.sub(r"\blow[- ]csat\b", " ", text, flags=re.IGNORECASE)
    for name, values in (("priority", PRIORITIES), ("customer_segment", SEGMENTS)):
        for value in values:
            if re.search(rf"\b{re.escape(value)}\b", without_csat, re.IGNORECASE):
                filters[name] = value
    return filters


def merge_follow_up(previous: str, current: str) -> str:
    """Combine a follow-up with the question it refers to.

    A new segment or priority replaces the earlier one, so "what about SMB?"
    after an Enterprise question does not search for both.
    """
    current_filters = question_filters(current)
    for name, values in (("priority", PRIORITIES), ("customer_segment", SEGMENTS)):
        if name in current_filters:
            for value in values:
                previous = re.sub(
                    rf"\b{re.escape(value)}\b", "", previous, flags=re.IGNORECASE
                )
    return " ".join(f"{previous} {current}".split())[-500:]


def ticket_insight(
    question: str,
    documents: Sequence[KnowledgeDocument],
) -> TicketInsight | None:
    """Answer counting, ranking, and low-satisfaction questions, or return None."""
    is_count = bool(_COUNT.search(question))
    is_ranking = bool(_RANKING.search(question))
    is_unhappy = bool(_UNHAPPY.search(question))
    if not (is_count or is_ranking or is_unhappy):
        return None

    filters = question_filters(question)
    topics = _topics(question)
    matching = [
        document
        for document in documents
        if all(document.metadata.get(key) == value for key, value in filters.items())
        and (not is_unhappy or _csat(document) <= 2)
        and _covers(document, topics.values())
    ]
    scope = _describe(filters, topics, is_unhappy)

    if is_count:
        citations = [document.document_id for document in matching[:5]]
        answer = f"{len(matching)} of {len(documents)} tickets match{scope}."
        if citations:
            answer += " Examples: " + _cite(citations)
        return TicketInsight(answer, citations)
    if not matching:
        return None
    if is_ranking:
        counts = Counter(
            str(document.metadata.get("theme") or "Other") for document in matching
        )
        leaders = [theme for theme, _ in counts.most_common(5)]
        # One example per theme, so every ranked line has evidence behind it.
        examples = {
            theme: next(
                document.document_id
                for document in matching
                if str(document.metadata.get("theme") or "Other") == theme
            )
            for theme in leaders
        }
        lines = [
            f"{theme}: {counts[theme]} ticket{'' if counts[theme] == 1 else 's'}, "
            f"for example [{examples[theme]}]"
            for theme in leaders
        ]
        return TicketInsight(
            f"Top ticket themes{scope}:\n" + "\n".join(lines),
            list(examples.values()),
        )
    worst = sorted(matching, key=_csat)[:5]
    return TicketInsight(
        f"{len(matching)} tickets match{scope}. Lowest satisfaction first:\n"
        + "\n".join(f"{item.title} [{item.document_id}]" for item in worst),
        [item.document_id for item in worst],
    )


def topic_query(question: str) -> str:
    """Reduce a question to the words that describe ticket content.

    Segment and priority already act as filters, and words like "error" rarely
    appear in the tickets they describe.
    """
    vague = {stem(word) for word in ("error", "failure", "fail", "bug", "trouble")}
    words = [word for word, value in _topics(question).items() if value.isdisjoint(vague)]
    return " ".join(words) or question


def _topics(question: str) -> dict[str, set[str]]:
    aliases = {stem(name): values for name, values in TOPIC_ALIASES.items()}
    topics: dict[str, set[str]] = {}
    for word, stemmed in content_stems(question).items():
        if stemmed in _GENERIC:
            continue
        topics[word] = {stemmed, *(stem(item) for item in aliases.get(stemmed, []))}
    return topics


def _covers(document: KnowledgeDocument, topics) -> bool:
    stems = text_stems(f"{document.title} {document.content}")
    return all(topic & stems for topic in topics)


def _csat(document: KnowledgeDocument) -> float:
    try:
        return float(document.metadata["csat_score"])
    except (KeyError, TypeError, ValueError):
        return 99


def _describe(
    filters: dict[str, str],
    topics: dict[str, set[str]],
    is_unhappy: bool,
) -> str:
    """State the applied filters so a reader can check the number."""
    parts = []
    if "customer_segment" in filters:
        parts.append(f"segment {filters['customer_segment']}")
    if "priority" in filters:
        parts.append(f"priority {filters['priority']}")
    if is_unhappy:
        parts.append("CSAT 2 or lower")
    if topics:
        parts.append("topic " + " + ".join(topics))
    return f" ({', '.join(parts)})" if parts else ""


def _cite(citations: Sequence[str]) -> str:
    return ", ".join(f"[{item}]" for item in citations)
