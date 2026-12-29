import logging
import re
import warnings

from refex.extractors.case import CaseRefExtractorMixin
from refex.extractors.law import DivideAndConquerLawRefExtractorMixin, _apply_mask_intervals, _track_recovery
from refex.models import RefMarker
from refex.orchestrator import CitationExtractor

logger = logging.getLogger(__name__)


class RefExtractor(DivideAndConquerLawRefExtractorMixin, CaseRefExtractorMixin):
    """Legacy extractor API — use ``CitationExtractor`` for new code.

    .. deprecated:: 0.7.0
       Use :class:`refex.orchestrator.CitationExtractor` instead.

    New consumers should use::

        from refex.orchestrator import CitationExtractor
        extractor = CitationExtractor()
        result = extractor.extract(text)
    """

    do_law_refs = True
    do_case_refs = True

    def extract(self, content_html: str, is_html: bool = False) -> tuple[str, list[RefMarker]]:
        """Extract references and return ``(content, markers)``.

        .. deprecated:: 0.7.0
           The first element of the tuple (content with ``[ref=...]``
           markers) is now always the plain input text.  Use
           ``CitationExtractor`` for new code.
        """
        if is_html:
            warnings.warn(
                "is_html is deprecated. Use CitationExtractor with format='html' instead: "
                "CitationExtractor().extract(text, fmt='html')",
                DeprecationWarning,
                stacklevel=2,
            )

        content = self.remove_markers(content_html)
        # H2: No longer inserts [ref=UUID]...[/ref] markers into content.
        # The first tuple element is now the plain text for backward compat.
        return content, self._extract_markers(content, is_html)

    def _extract_markers(
        self, content: str, is_html: bool = False, *, occupied: list[tuple[int, int]] | None = None
    ) -> list[RefMarker]:
        """Append recovered sections only outside existing law, case and model spans."""
        reference_markers: list[RefMarker] = []
        additions: list[RefMarker] = []
        if self.do_law_refs:
            with _track_recovery() as recovered:
                markers = self.extract_law_ref_markers(content, is_html)
            for marker in markers:
                if marker.uuid in recovered:
                    additions.append(marker)
                else:
                    reference_markers.append(marker)

            logger.debug("Extracted law ref markers: %i", len(markers))

        if self.do_case_refs:
            markers = self.extract_case_ref_markers(content)
            reference_markers.extend(markers)

            logger.debug("Extracted case ref markers: %i", len(markers))

        if additions:
            claimed = [(m.start, m.end) for m in reference_markers]
            if occupied:
                claimed.extend(occupied)
            unclaimed = _apply_mask_intervals(content, claimed)
            reference_markers.extend(m for m in additions if unclaimed[m.start : m.end] == m.text)

        return reference_markers

    def extract_citations(self, text: str, **kwargs):
        """Extract citations using the new typed API.

        This is the recommended method for new code.  Returns an
        ``ExtractionResult`` with typed ``Citation`` objects.

        Args:
            text: Plain text or HTML content.
            **kwargs: Passed to ``CitationExtractor.extract()``
                      (e.g. ``fmt="html"``).
        """
        extractor = CitationExtractor()
        return extractor.extract(text, **kwargs)

    @staticmethod
    def remove_markers(value: str) -> str:
        return re.sub(r"\[ref=([-a-z0-9]+)\](.*?)\[\/ref\]", r"\2", value)
