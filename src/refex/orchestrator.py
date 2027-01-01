"""Extraction orchestrator (C4) — merges results from multiple engines.

This is the new top-level API.  It replaces the old ``RefExtractor``
for consumers who want typed ``Citation`` objects.  The old
``RefExtractor`` is preserved for backward compatibility and delegates
internally to this orchestrator via an adapter (C5/C6).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from itertools import groupby

from refex.citations import (
    Citation,
    CitationRelation,
    ExtractionResult,
)
from refex.document import Document, make_document, map_span_to_raw
from refex.engines.regex import RegexCaseExtractor, RegexLawExtractor, _assign_recovered_ids
from refex.extractors.law import _apply_mask_intervals, _track_recovery
from refex.protocols import Extractor
from refex.resolver import resolve_short_forms

logger = logging.getLogger(__name__)


@dataclass
class CitationExtractor:
    """Orchestrator that runs multiple extraction engines and merges results.

    Usage::

        extractor = CitationExtractor()  # uses default regex engines
        result = extractor.extract("Gemäß § 433 BGB ...")
        for cit in result.citations:
            print(cit.type, cit.span.text)
    """

    engines: list[Extractor] = field(
        default_factory=lambda: [
            RegexLawExtractor(),
            RegexCaseExtractor(),
        ]
    )

    def extract(self, content: str | Document, **kwargs) -> ExtractionResult:
        """Extract citations from text or a Document.

        Args:
            content: Plain text string, or a ``Document`` object.
                     Strings are auto-wrapped via ``make_document()``.
            **kwargs: Passed to ``make_document()`` when *content* is a string
                      (e.g. ``format="html"``, ``source_profile="oldp-html"``).
        """
        if isinstance(content, str):
            doc = make_document(content, **kwargs)
        else:
            doc = content

        text = doc.text

        all_citations: list[Citation] = []
        all_relations: list[CitationRelation] = []

        deferred: list[list[Citation]] = []
        partial_lists = {}
        for engine in self.engines:
            with _track_recovery() as recovered:
                citations, relations = engine.extract(text)
            all_relations.extend(relations)
            if not recovered:
                all_citations.extend(citations)
                continue
            additions = []
            for span, group in groupby(citations, key=lambda c: c.span):
                members = []
                original = []
                indices = []
                for citation in group:
                    if (span, citation.id) in recovered:
                        # A projected newline can hide a Markdown heading or an HTML block boundary.
                        if "\n" not in span.text or map_span_to_raw(span, doc).text == span.text:
                            additions.append(citation)
                        continue
                    if (span, citation.id, "section") in recovered:
                        indices.append(len(members))
                    else:
                        original.append(citation)
                    members.append(citation)
                all_citations.extend(original)
                if indices and original:
                    partial_lists[span] = original, members, indices
            if additions:
                deferred.append(additions)

        merged = _resolve_overlaps(all_citations)

        # Post-pass: resolve short-form citations and detect relations
        resolved, new_relations = resolve_short_forms(merged, text)
        all_relations.extend(new_relations)

        if not deferred and not partial_lists:
            return ExtractionResult(citations=resolved, relations=all_relations)

        # Recovered sections must never displace a match or redirect a short form or relation.
        used = {c.id for c in all_citations}
        if deferred:
            occupied = [(c.span.start, c.span.end) for c in all_citations]
            for additions in deferred:
                unclaimed = _apply_mask_intervals(text, occupied)
                accepted = [c for c in additions if unclaimed[c.span.start : c.span.end] == c.span.text]
                _assign_recovered_ids(accepted, used)
                occupied.extend((c.span.start, c.span.end) for c in accepted)
                resolved.extend(accepted)
            resolved.sort(key=lambda c: c.span.start)

        if partial_lists:
            completed = []
            for span, group in groupby(resolved, key=lambda c: c.span):
                current = list(group)
                if span in partial_lists:
                    original, members, indices = partial_lists[span]
                    # Complete the span only if the original list survived overlap resolution intact.
                    if current == original:
                        _assign_recovered_ids(members, used, indices)
                        current = members
                completed.extend(current)
            resolved = completed

        return ExtractionResult(citations=resolved, relations=all_relations)


def _resolve_overlaps(citations: list[Citation]) -> list[Citation]:
    """Remove *proper* overlapping citations, keeping the higher-confidence one.

    Two citations with **identical** spans are treated as co-located rather
    than overlapping: enumeration markers like "§§ 500a, 500b BGB" emit one
    LawCitation per section, all sharing the same marker span, and both
    must survive. Only spans that partially overlap (different start/end)
    trigger dedupe; in that case higher ``confidence`` wins, ties broken
    by longer span, then by first occurrence.
    """
    if not citations:
        return []

    # Sort by start, then by length descending
    sorted_cits = sorted(citations, key=lambda c: (c.span.start, -(c.span.end - c.span.start)))

    result: list[Citation] = []
    last_end = -1
    last_start = -1

    for cit in sorted_cits:
        if cit.span.start >= last_end:
            # No overlap with the previous accepted citation.
            result.append(cit)
            last_start = cit.span.start
            last_end = cit.span.end
        elif cit.span.start == last_start and cit.span.end == last_end:
            # Identical span — co-located citation from the same marker
            # (e.g. enumeration "§§ 3, 4 BGB" yields one cite per section).
            result.append(cit)
        else:
            # Proper overlap: keep the higher-confidence citation.
            prev = result[-1]
            if cit.confidence > prev.confidence:
                result[-1] = cit
                last_start = cit.span.start
                last_end = cit.span.end

    return result
