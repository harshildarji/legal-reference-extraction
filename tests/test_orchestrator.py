"""Tests for the CitationExtractor orchestrator and regex engines (Stream C)."""

from copy import deepcopy

from refex.citations import CaseCitation, CitationRelation, ExtractionResult, LawCitation, Span, make_citation_id
from refex.compat import citations_to_ref_markers
from refex.document import make_document, map_span_to_raw
from refex.engines.regex import RegexCaseExtractor, RegexLawExtractor
from refex.models import RefType
from refex.orchestrator import CitationExtractor, _resolve_overlaps


class TestRegexLawExtractor:
    def test_simple_ref(self):
        ext = RegexLawExtractor()
        cits, rels = ext.extract("Gemäß § 433 BGB ist der Käufer verpflichtet.")
        assert len(cits) >= 1
        law = next(c for c in cits if isinstance(c, LawCitation))
        assert law.book == "bgb"
        assert law.number == "433"
        assert law.type == "law"

    def test_multi_ref(self):
        ext = RegexLawExtractor()
        cits, rels = ext.extract("Laut §§ 3, 4 BGB gilt dies.")
        assert len(cits) >= 2
        sections = {c.number for c in cits if isinstance(c, LawCitation)}
        assert "3" in sections
        assert "4" in sections

    def test_no_match(self):
        ext = RegexLawExtractor()
        cits, _ = ext.extract("Ein Satz ohne jegliche Paragraphen.")
        assert len(cits) == 0

    def test_span_integrity(self):
        text = "Wegen § 154 Abs. 1 VwGO fallen die Kosten an."
        ext = RegexLawExtractor()
        cits, _ = ext.extract(text)
        for c in cits:
            assert text[c.span.start : c.span.end] == c.span.text

    def test_nbsp_section_sign(self):
        """Non-breaking space after § should still match."""
        ext = RegexLawExtractor()
        cits, _ = ext.extract("nach §\xa042 Abs. 1 VwGO bezüglich")
        assert len(cits) >= 1
        assert any(c.number == "42" for c in cits if isinstance(c, LawCitation))

    def test_full_name_citation(self):
        ext = RegexLawExtractor()
        cits, _ = ext.extract("§ 40 des Verwaltungsverfahrensgesetzes ist anwendbar.")
        assert len(cits) >= 1
        law = next(c for c in cits if isinstance(c, LawCitation))
        assert "verwaltungsverfahrensgesetz" in (law.book or "")

    def test_nbsp_preserves_an_existing_match(self):
        text = "§\xa042 Abs. 1 VwGO und §\xa0433\xa0BGB"
        citations, _ = RegexLawExtractor().extract(text)
        assert [(c.book, c.number) for c in citations] == [("vwgo", "42"), ("bgb", "433")]

    def test_only_recovered_sections_receive_distinct_ids(self):
        text = "§§ 2, 4 BGB und §§\xa03,\xa03,\xa05\xa0UWG."
        engine = RegexLawExtractor()
        citations, _ = engine.extract(text)
        assert [c.number for c in citations] == ["2", "4", "3", "3", "5"]
        original = make_citation_id(citations[0].span, "regex")
        assert [c.id for c in citations[:2]] == [original, original]
        assert citations[2].id == make_citation_id(citations[2].span, "regex")
        assert len({c.id for c in citations}) == 4
        assert engine.extract(text)[0] == citations
        assert CitationExtractor().extract(text).citations == citations


class TestRegexCaseExtractor:
    def test_simple_case_ref(self):
        ext = RegexCaseExtractor()
        cits, _ = ext.extract("BVerwG, Urteil vom 20. Februar 2013, - 10 C 23.12 -")
        assert len(cits) >= 1
        case = next(c for c in cits if isinstance(c, CaseCitation))
        assert case.type == "case"
        assert case.file_number is not None

    def test_span_integrity(self):
        text = "Das OVG hat entschieden (Az. 1 A 100/20)."
        ext = RegexCaseExtractor()
        cits, _ = ext.extract(text)
        for c in cits:
            assert text[c.span.start : c.span.end] == c.span.text

    def _case_fns(self, text):
        cits, _ = RegexCaseExtractor().extract(text)
        return [c.file_number for c in cits if isinstance(c, CaseCitation)]

    def test_four_digit_year_not_truncated(self):
        # Regression: "295/2001" was truncated to "295/20".
        assert "VIII ZR 295/2001" in self._case_fns("BGH, VIII ZR 295/2001")
        # 2-digit year still works.
        assert "VIII ZR 295/01" in self._case_fns("BGH, VIII ZR 295/01")

    def test_eu_court_case_numbers(self):
        cits, _ = RegexCaseExtractor().extract("EuGH, Urteil vom 25.07.2002 - C-459/99 - sowie EuG - T-201/04 -")
        cases = {c.file_number: c.court for c in cits if isinstance(c, CaseCitation)}
        assert cases.get("C-459/99") == "EuGH"
        assert cases.get("T-201/04") == "EuG"

    def test_eu_court_appeal_suffix(self):
        assert "C-23/2018 P" in self._case_fns("EuGH - C-23/2018 P -")

    def test_comma_grouped_proceedings(self):
        fns = self._case_fns("BVerfG, Beschluss - 1 BvL 39/69, 40/69, 41/69 -")
        assert "1 BvL 39/69" in fns
        assert "1 BvL 40/69" in fns
        assert "1 BvL 41/69" in fns

    def test_roman_lowercase_chamber(self):
        assert "Ib ZR 60/62" in self._case_fns("BGH Ib ZR 60/62")

    def test_bverwg_dot_separator_preserved(self):
        # No regression for the BVerwG "number.year" form.
        assert "10 C 23.12" in self._case_fns("BVerwG, Urteil - 10 C 23.12 -")


class TestCitationExtractor:
    def test_default_engines(self):
        ext = CitationExtractor()
        assert len(ext.engines) == 2

    def test_extracts_law_and_case(self):
        text = "Gemäß § 433 BGB (vgl. BVerwG, Az. 10 C 23.12) ist dies so."
        ext = CitationExtractor()
        result = ext.extract(text)
        types = {c.type for c in result.citations}
        assert "law" in types

    def test_result_type(self):
        ext = CitationExtractor()
        result = ext.extract("§ 1 BGB")
        assert isinstance(result, ExtractionResult)

    def test_span_integrity_all(self):
        text = "§ 433 Abs. 1 BGB und § 812 BGB regeln verschiedene Ansprüche."
        ext = CitationExtractor()
        result = ext.extract(text)
        for c in result.citations:
            actual = text[c.span.start : c.span.end]
            assert actual == c.span.text, f"Span mismatch: {actual!r} != {c.span.text!r}"

    def test_empty_input(self):
        ext = CitationExtractor()
        result = ext.extract("")
        assert result.citations == []

    def test_no_overlap_in_output(self):
        text = "§ 433 BGB und § 812 BGB"
        ext = CitationExtractor()
        result = ext.extract(text)
        # Two disjoint cites — neither equals the other's span.
        sorted_cits = sorted(result.citations, key=lambda c: c.span.start)
        for i in range(len(sorted_cits) - 1):
            a, b = sorted_cits[i], sorted_cits[i + 1]
            assert a.span.end <= b.span.start or (a.span.start == b.span.start and a.span.end == b.span.end)

    def test_enumeration_keeps_all_sections(self):
        """Co-located cites from one enumeration marker must all survive.

        ``RegexLawExtractor`` emits one ``LawCitation`` per section in
        "§§ 500a, 500b BGB", all sharing the same marker span. The
        orchestrator's ``_resolve_overlaps`` pass historically treated
        identical spans as overlaps and dropped all but one — this test
        pins the corrected behaviour: identical spans are co-located,
        not overlapping.
        """
        text = "Laut §§ 3, 4 BGB gilt dies."
        ext = CitationExtractor()
        result = ext.extract(text)
        law_cits = [c for c in result.citations if isinstance(c, LawCitation)]
        sections = {c.number for c in law_cits}
        assert "3" in sections, sections
        assert "4" in sections, sections

    def test_nbsp_preserves_existing_relation_and_order(self):
        text = "§ 433 BGB (auch § 434\xa0BGB) i.V.m. § 437 BGB."
        result = CitationExtractor().extract(text)
        assert [c.number for c in result.citations] == ["433", "434", "437"]
        first, recovered, last = result.citations
        assert recovered.span.text == "§ 434\xa0BGB"
        (relation,) = result.relations
        assert (relation.relation, relation.source_id, relation.target_id) == ("ivm", first.id, last.id)

    def test_line_wrap_preserves_existing_ids_and_relation(self):
        text = "§ 433 BGB (auch § 434\nBGB) i.V.m. § 437 BGB."
        result = CitationExtractor().extract(text)
        first, recovered, last = result.citations
        assert recovered.span == Span(16, 25, "§ 434\nBGB")
        assert first.id == make_citation_id(Span(0, 9, "§ 433 BGB"), "regex")
        assert last.id == make_citation_id(Span(34, 43, "§ 437 BGB"), "regex")
        assert result.relations == [CitationRelation(first.id, last.id, "ivm", Span(27, 33, "i.V.m."))]

    def test_line_wrap_requires_contiguous_source_text(self):
        extractor = CitationExtractor()
        for fmt, raw in [("html", "<p>§ 433</p>BGB"), ("markdown", "§ 433\n# BGB")]:
            doc = make_document(raw, fmt=fmt)
            assert doc.text == "§ 433\nBGB"
            assert extractor.extract(doc).citations == []
        doc = make_document("**§ 433\nBGB**", fmt="markdown")
        (citation,) = extractor.extract(doc).citations
        assert map_span_to_raw(citation.span, doc).text == "§ 433\nBGB"

    def test_delegating_engines_preserve_ids_and_relations(self):
        class TypedDelegate(RegexLawExtractor):
            def extract(self, text):
                return super().extract(text)

        class MarkerDelegate(RegexLawExtractor):
            def extract_law_ref_markers(self, content, is_html=False):
                return super().extract_law_ref_markers(content, is_html)

        class CopiedMarkers(MarkerDelegate):
            def extract_law_ref_markers(self, content, is_html=False):
                return deepcopy(super().extract_law_ref_markers(content, is_html))

        class CopiedCitations(TypedDelegate):
            def extract(self, text):
                return deepcopy(super().extract(text))

        text = "§ 433 BGB (auch § 434\xa0BGB) i.V.m. § 437 BGB."
        first_id = make_citation_id(Span(0, 9, "§ 433 BGB"), "regex")
        last_id = make_citation_id(Span(34, 43, "§ 437 BGB"), "regex")
        link = CitationRelation(first_id, last_id, "ivm", Span(27, 33, "i.V.m."))
        for engine in (TypedDelegate(), MarkerDelegate(), CopiedMarkers(), CopiedCitations()):
            result = CitationExtractor([engine]).extract(text)
            assert [c.number for c in result.citations] == ["433", "434", "437"]
            assert [result.citations[i].id for i in (0, 2)] == [first_id, last_id]
            assert result.relations == [link]
            group = CitationExtractor([engine]).extract("§§\xa03,\xa05\xa0UWG")
            assert len({c.id for c in group.citations}) == 2

    def test_delegating_engine_respects_filter_and_model_span(self):
        text = "§ 433\xa0BGB und § 434\xa0BGB und § 435\xa0BGB"
        model = LawCitation(span=Span(2, 9, text[2:9]), id="existing", source="model", confidence=0.9)

        class Filter(RegexLawExtractor):
            def extract(self, text):
                citations, relations = super().extract(text)
                return [c for c in citations if c.number != "434"], relations

        class Model:
            def extract(self, text):
                return [model], []

        result = CitationExtractor([Filter(), Model()]).extract(text)
        assert result.citations[0] == model
        assert [c.number for c in result.citations[1:]] == ["435"]

    def test_recovered_id_cannot_claim_an_existing_engine_id(self):
        text = "§ 433\xa0BGB, 1 A 2/03, § 434 BGB"
        existing_id = make_citation_id(Span(0, 9, text[:9]), "regex")
        case = CaseCitation(span=Span(11, 19, text[11:19]), id=existing_id)
        law_id = make_citation_id(Span(21, 30, text[21:]), "regex")
        link = CitationRelation(existing_id, law_id, "siehe")

        class OtherEngine:
            def extract(self, text):
                return [case], [link]

        result = CitationExtractor([RegexLawExtractor(), OtherEngine()]).extract(text)
        recovered, existing, law = result.citations
        assert existing == case
        assert law.id == law_id
        assert recovered.id not in {existing_id, law_id}
        assert result.relations == [link]

    def test_nbsp_respects_other_engines_and_repeated_occurrences(self):
        text = "§ 433\xa0BGB und § 433\xa0BGB und § 433\xa0BGB"
        case = CaseCitation(span=Span(0, 9, text[:9]), id="existing")

        class OtherEngine:
            def extract(self, text):
                return [case], []

        extractor = CitationExtractor(engines=[RegexLawExtractor(), OtherEngine(), RegexLawExtractor()])
        result = extractor.extract(text)
        assert result.citations[0] == case
        assert [c.span.start for c in result.citations[1:]] == [14, 28]
        assert len({c.id for c in result.citations}) == 3

    def test_nbsp_respects_inherited_and_overridden_engines(self):
        class Inherited(RegexLawExtractor):
            pass

        class Custom(RegexLawExtractor):
            def extract(self, text):
                return [case], []

        text = "§ 433\xa0BGB"
        case = CaseCitation(span=Span(0, len(text), text), id="custom")
        result = CitationExtractor(engines=[Inherited(), Custom()]).extract(text)
        assert result.citations == [case]

    def test_nbsp_keeps_the_original_short_form_target(self):
        text = "§ 433 BGB (auch § 154\xa0VwGO) und § 434"
        short = LawCitation(span=Span(text.index("§ 434"), len(text), "§ 434"), id="short", number="434")

        class ShortFormEngine:
            def extract(self, text):
                return [short], []

        result = CitationExtractor(engines=[RegexLawExtractor(), ShortFormEngine()]).extract(text)
        first, recovered, resolved = result.citations
        assert recovered.book == "vwgo"
        assert resolved.resolves_to == first.id
        assert resolved.book == "bgb"

    def test_nbsp_offsets_in_projected_text(self):
        for fmt, raw in [("html", "<p>§\xa0433\xa0BGB</p>"), ("markdown", "**§\xa0433\xa0BGB**")]:
            doc = make_document(raw, fmt=fmt)
            (citation,) = CitationExtractor().extract(doc).citations
            assert citation.span.text == doc.text[citation.span.start : citation.span.end] == "§\xa0433\xa0BGB"
            assert map_span_to_raw(citation.span, doc).text == "§\xa0433\xa0BGB"


class TestResolveOverlaps:
    def test_no_overlaps(self):
        cits = [
            LawCitation(span=Span(0, 5, "§ 1 A"), book="a"),
            LawCitation(span=Span(10, 15, "§ 2 B"), book="b"),
        ]
        result = _resolve_overlaps(cits)
        assert len(result) == 2

    def test_removes_overlap(self):
        cits = [
            LawCitation(span=Span(0, 10, "§ 1 A long"), book="a"),
            LawCitation(span=Span(5, 15, "A long § 2"), book="b"),
        ]
        result = _resolve_overlaps(cits)
        assert len(result) == 1

    def test_higher_confidence_wins(self):
        cits = [
            LawCitation(span=Span(0, 10, "§ 1 A long"), book="a", confidence=0.5),
            LawCitation(span=Span(5, 15, "A long § 2"), book="b", confidence=0.9),
        ]
        result = _resolve_overlaps(cits)
        assert len(result) == 1
        assert result[0].book == "b"

    def test_empty_input(self):
        assert _resolve_overlaps([]) == []


class TestCompat:
    def test_citations_to_ref_markers(self):
        result = ExtractionResult(
            citations=[
                LawCitation(span=Span(6, 15, "§ 433 BGB"), book="bgb", number="433"),
                CaseCitation(span=Span(20, 30, "10 C 23.12"), court="BVerwG"),
            ]
        )
        markers = citations_to_ref_markers(result)
        assert len(markers) == 2
        assert markers[0].text == "§ 433 BGB"
        assert markers[0].references[0].ref_type == RefType.LAW
        assert markers[0].references[0].book == "bgb"
        assert markers[1].references[0].ref_type == RefType.CASE

    def test_round_trip_law(self):
        """New API → legacy markers → check fields preserved."""
        result = ExtractionResult(
            citations=[
                LawCitation(
                    span=Span(0, 10, "§ 433 BGB"),
                    book="bgb",
                    number="433",
                ),
            ]
        )
        markers = citations_to_ref_markers(result)
        ref = markers[0].references[0]
        assert ref.ref_type == RefType.LAW
        assert ref.book == "bgb"
        assert ref.section == "433"

    def test_round_trip_case(self):
        result = ExtractionResult(
            citations=[
                CaseCitation(
                    span=Span(0, 15, "10 C 23.12"),
                    court="BVerwG",
                    file_number="10 C 23.12",
                    date="2013-02-20",
                ),
            ]
        )
        markers = citations_to_ref_markers(result)
        ref = markers[0].references[0]
        assert ref.ref_type == RefType.CASE
        assert ref.court == "BVerwG"
        assert ref.file_number == "10 C 23.12"
        assert ref.date == "2013-02-20"
