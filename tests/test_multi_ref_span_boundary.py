"""A ``§§`` marker must stop at its own book code, not run on to a later one.

The ``multi`` pattern matches a bounded run of legal-reference characters after
``§§`` and then requires a book code. That run was greedy, so within its
200-character budget it reached the *farthest* book code rather than the
nearest -- swallowing whole clauses of prose, and merging genuinely separate
citations into one marker:

    §§ 2 bis 9 BauNVO für die darin beschriebenen Baugebiete ist die
    allgemeine Zweckbestimmung in § 10 BauNVO

Downstream that is one marker with eight references instead of two citations,
and the marker text stored for display is a sentence fragment. It also breaks
any consumer that keys on marker text: a scoping query looking for "§§ N und M"
matches these as a prefix, which is how a data-cleanup pass came to mis-scope
itself by several hundred documents.
"""

from xml.etree import ElementTree

import pytest

from refex.citations import CitationRelation, LawCitation, Span, make_citation_id
from refex.document import make_document
from refex.engines.regex import RegexLawExtractor
from refex.orchestrator import CitationExtractor
from refex.serializers import to_akn_ref


def _spans(text: str) -> set[str]:
    extractor = CitationExtractor(engines=[RegexLawExtractor()])
    result = extractor.extract(make_document(f"<p>{text}</p>", fmt="html"))
    return {c.span.text for c in result.citations if type(c).__name__ == "LawCitation"}


class TestSpanStopsAtItsOwnBook:
    def test_prose_between_two_citations_is_not_swallowed(self):
        spans = _spans(
            "Anders als im jeweiligen Absatz 1 der §§ 2 bis 9 BauNVO für die "
            "darin beschriebenen Baugebiete ist die allgemeine Zweckbestimmung "
            "in § 10 BauNVO nicht geregelt."
        )
        assert spans == {"§§ 2 bis 9 BauNVO", "§ 10 BauNVO"}

    def test_two_books_stay_separate(self):
        spans = _spans(
            "Rechtsgrundlage in der aufgrund der §§ 4 und 142 GemO und der §§ 2 und 9 KAG 1996 erlassenen Satzung."
        )
        assert spans == {"§§ 4 und 142 GemO", "§§ 2 und 9 KAG"}

    def test_span_does_not_run_into_the_next_sentence(self):
        spans = _spans("Die nach §§ 10, 11 TKG zu überprüfen. Denn der Marktregulierung unterliegen nur solche Märkte.")
        assert spans == {"§§ 10, 11 TKG"}

    @pytest.mark.parametrize(
        "text",
        [
            "Anders als der §§ 2 bis 9 BauNVO ist die Zweckbestimmung in § 10 BauNVO offen.",
            "Nach §§ 4 und 142 GemO und der §§ 2 und 9 KAG gilt.",
        ],
    )
    def test_no_span_contains_a_sentence(self, text):
        """No marker may carry a run of prose words."""
        for span in _spans(text):
            assert len(span) <= 40, f"span looks like prose: {span!r}"


class TestBookContinuation:
    @pytest.mark.parametrize(
        "head, separator, last, book, number, middle",
        [
            ("§§ 7 Abs. 1 StVG", ", 18 Abs. 1, ", "823 Abs. 1 BGB", "bgb", "823", [("18 Abs. 1", "bgb", "18")]),
            ("§§ 66\xa0Abs. 1 ArbGG", ", ", "520\xa0Abs. 2 ZPO", "zpo", "520", []),
        ],
    )
    def test_recover_final_section_with_explicit_book(self, law_extractor, head, separator, last, book, number, middle):
        text = head + separator + last
        first, recovered, *added = law_extractor.extract(text)[1]
        assert first.text == head
        assert (recovered.start, recovered.end, recovered.text) == (len(head + separator), len(text), last)
        assert [(ref.book, ref.section) for ref in recovered.references] == [(book, number)]
        assert len(added) == len(middle)
        assert [(m.text, r.book, r.section) for m in added for r in m.references] == middle
        assert all(text[m.start : m.end] == m.text for m in added)

    @pytest.mark.parametrize(
        "head, tail, book, number",
        [
            ("§§ 47 Abs. 6 und Abs. 1 Nr. 2 VwGO", "18 AGVwGO", "agvwgo", "18"),
            ("§§ 8 Abs.2 ArbGG", "511 Abs. 1 ZPO", "zpo", "511"),
            ("§§ 34 Abs. 2, 69 a Abs. 3 Nr. 4 StVZO", "24 StVG", "stvg", "24"),
        ],
    )
    def test_follow_complex_section_group(self, law_extractor, head, tail, book, number):
        first, added = law_extractor.extract(f"{head}, {tail}")[1]
        assert first.text == head
        assert added.text == tail
        assert [(r.book, r.section) for r in added.references] == [(book, number)]

    @pytest.mark.parametrize("body", ["12.01.2020", "12 und die Klage nach", "12 Abs."])
    def test_skip_continuation_after_invalid_head(self, body):
        assert "5 ZPO" not in _spans(f"§§ {body} BGB, 5 ZPO")

    def test_later_group_preserves_ids_and_relation(self):
        text = "§§ 57 Abs. 2 VwGO, 222 Abs. 1 ZPO, 187 Abs. 1, 188 Abs.\xa02 BGB i.V.m. § 4 BGB"
        result = CitationExtractor().extract(text)
        first, second, left, right, linked = result.citations
        assert [(c.span, c.book, c.number) for c in (left, right)] == [
            (Span(35, 45, "187 Abs. 1"), "bgb", "187"),
            (Span(47, 61, "188 Abs.\xa02 BGB"), "bgb", "188"),
        ]
        assert first.id == make_citation_id(Span(0, 17, "§§ 57 Abs. 2 VwGO"), "regex")
        assert second.id == make_citation_id(Span(19, 33, "222 Abs. 1 ZPO"), "regex")
        assert linked.id == make_citation_id(Span(69, 76, "§ 4 BGB"), "regex")
        assert result.relations == [CitationRelation(first.id, linked.id, "ivm", Span(62, 68, "i.V.m."))]

    def test_successive_books_follow_existing_markers(self, law_extractor):
        text = (
            "§§ 152 Abs. 1 VwGO, 68 Abs. 1 Satz 5, 66 Abs. 3 Satz 3 GKG, "
            "222 Abs. 1 ZPO, 188 Abs. 2 BGB. § 1\xa0Handelsgesetzbuch."
        )
        markers = law_extractor.extract(text)[1]
        assert [m.text for m in markers] == [
            "§§ 152 Abs. 1 VwGO",
            "66 Abs. 3 Satz 3 GKG",
            "§ 1\xa0Handelsgesetzbuch",
            "68 Abs. 1 Satz 5",
            "222 Abs. 1 ZPO",
            "188 Abs. 2 BGB",
        ]

    @pytest.mark.parametrize(
        "group", ["188 Abs. 2 und 4 BGB", "188 Abs. 2, 4 Satz 1 BGB", "188 Ziff. 1 BGB", "188 ZPO", "188 FantasieG"]
    )
    def test_stop_at_first_unconfirmed_book_group(self, group):
        text = f"§§ 57 Abs. 2 VwGO, 222 Abs. 1 ZPO, {group}, 3 ArbGG"
        assert _spans(text) == {"§§ 57 Abs. 2 VwGO", "222 Abs. 1 ZPO"}

    def test_partial_second_group_cannot_start_another_group(self):
        text = "§§ 57 Abs. 2 VwGO, 222 Abs. 1, 2, 3 Abs. 1 ZPO, 188 BGB"
        assert _spans(text) == {"§§ 57 Abs. 2 VwGO", "3 Abs. 1 ZPO"}

    def test_qualified_sections_preserve_ids_and_relation(self):
        text = "§§ 123 Abs. 3 VwGO, 920 Abs.\xa02, 294 Abs. 1 und 311 Abs. 2 ZPO i.V.m. § 4 BGB"
        result = CitationExtractor().extract(text)
        first, left, right, last, linked = result.citations
        assert [(c.span, c.book, c.number) for c in (left, right)] == [
            (Span(20, 30, "920 Abs.\xa02"), "zpo", "920"),
            (Span(32, 42, "294 Abs. 1"), "zpo", "294"),
        ]
        assert first.id == make_citation_id(Span(0, 18, "§§ 123 Abs. 3 VwGO"), "regex")
        assert last.id == make_citation_id(Span(47, 61, "311 Abs. 2 ZPO"), "regex")
        assert linked.id == make_citation_id(Span(69, 76, "§ 4 BGB"), "regex")
        assert result.relations == [CitationRelation(first.id, linked.id, "ivm", Span(62, 68, "i.V.m."))]

    @pytest.mark.parametrize("subunit", ["2", "2 Satz 1", "2 Nr. 1"])
    def test_final_absatz_does_not_turn_subunits_into_sections(self, subunit):
        text = f"§§ 66 Abs. 1 ArbGG, 520 Abs. 1, {subunit}, 3 Abs. 2 ZPO"
        assert _spans(text) == {"§§ 66 Abs. 1 ArbGG", "3 Abs. 2 ZPO"}

    def test_qualified_section_requires_a_recognized_final_section(self):
        assert _spans("§§ 66 Abs. 1 ArbGG, 520 Abs. 1, 521 Abs. 1 Ziff. 2 ZPO") == {"§§ 66 Abs. 1 ArbGG"}

    @pytest.mark.parametrize(
        "tail",
        [", 517, 519, 520", ", 517, 519 und 520", "\x3b 517\x3b 519\x3b 520", ", 517,\xa0519, 520"],
    )
    def test_leading_numbers_use_the_following_book(self, law_extractor, tail):
        text = f"§§ 66 Abs. 1 ArbGG{tail} ZPO"
        markers = sorted(law_extractor.extract(text)[1], key=lambda m: m.start)
        assert [(m.text, [(r.book, r.section) for r in m.references]) for m in markers] == [
            ("§§ 66 Abs. 1 ArbGG", [("arbgg", "66")]),
            ("517", [("zpo", "517")]),
            ("519", [("zpo", "519")]),
            ("520 ZPO", [("zpo", "520")]),
        ]
        assert all(text[m.start : m.end] == m.text for m in markers)

    @pytest.mark.parametrize("tail", ["520 Abs. 1 und 3 ZPO", "520\xa0Nr. 1, 2 ZPO"])
    def test_stop_at_first_qualifier(self, tail):
        result = CitationExtractor().extract(f"§§ 66 Abs. 1 ArbGG, 519, {tail}")
        assert [(c.span.text, c.book, c.number) for c in result.citations] == [
            ("§§ 66 Abs. 1 ArbGG", "arbgg", "66"),
            ("519", "zpo", "519"),
        ]

    @pytest.mark.parametrize(
        "tail",
        ["147 Abs. 1 und 4 StPO", "708 Nr. 11, 711 ZPO", "3 Ziff. 1 ZPO", "5 FantasieG", "3 VwVfG\nNRW"],
    )
    def test_skip_ambiguous_or_unrecognized_continuations(self, tail):
        assert _spans(f"§§ 46 Abs. 1 OWiG, {tail}") == {"§§ 46 Abs. 1 OWiG"}

    def test_nbsp_full_title_preserves_existing_citations_and_relation(self):
        text = "§§ 66 Abs. 1 ArbGG, 519,\xa0520 Zivilprozessordnung (ZPO) i.V.m. § 64 ArbGG"
        extractor = CitationExtractor()
        original = extractor.extract(text.replace("\xa0", " "))
        result = extractor.extract(text)
        first, bare, last, linked = result.citations
        assert [first, linked] == original.citations
        assert original.relations == [CitationRelation(first.id, linked.id, "ivm", Span(55, 61, "i.V.m."))]
        assert result.relations == original.relations
        assert [(c.span.text, c.book, c.number) for c in (bare, last)] == [
            ("519", "zivilprozessordnung", "519"),
            ("520 Zivilprozessordnung", "zivilprozessordnung", "520"),
        ]

    def test_full_title_requires_nbsp_in_the_same_list(self):
        text = "Nach\xa0§§ 66 Abs. 1 ArbGG, 519, 520 Zivilprozessordnung (ZPO)"
        assert _spans(text) == {"§§ 66 Abs. 1 ArbGG"}

    def test_nbsp_titles_follow_existing_recoveries(self, law_extractor):
        text = (
            "§ 1\xa0Handelsgesetzbuch. §§ 66 Abs. 1 ArbGG, 520\xa0Zivilprozessordnung. "
            "§ 433\xa0BGB. §§ 91 Abs. 1 ZPO, 45 GKG."
        )
        markers = law_extractor.extract(text)[1]
        assert [m.text for m in markers] == [
            "§§ 66 Abs. 1 ArbGG",
            "§§ 91 Abs. 1 ZPO",
            "§ 433\xa0BGB",
            "45 GKG",
            "§ 1\xa0Handelsgesetzbuch",
            "520\xa0Zivilprozessordnung",
        ]

    def test_nbsp_recovers_qualified_section_without_redirecting_relation(self):
        text = "§§\xa0167 VwGO, 708 Nr.\xa011, 711 ZPO i.V.m. § 64 ArbGG"
        result = CitationExtractor().extract(text)
        first, added, last = result.citations
        assert first.id == make_citation_id(Span(1, 11, "§\xa0167 VwGO"), "regex")
        assert last.id == make_citation_id(Span(40, 50, "§ 64 ArbGG"), "regex")
        assert added.span == Span(13, 23, "708 Nr.\xa011")
        assert (added.book, added.number) == ("zpo", "708")
        assert added.id == make_citation_id(added.span, "regex")
        assert result.relations == [CitationRelation(first.id, last.id, "ivm", Span(33, 39, "i.V.m."))]

    def test_nbsp_recovers_leading_section_when_the_full_parse_stops_at_the_first_book(self):
        text = "§§\xa0167 Abs.\xa01 VwGO, 708 Nr.\xa010, 711 ZPO i.V.m. § 64 ArbGG"
        result = CitationExtractor().extract(text)
        first, added, last = result.citations
        assert (added.span, added.book, added.number) == (Span(20, 30, "708 Nr.\xa010"), "zpo", "708")
        assert first.id == make_citation_id(Span(1, 18, "§\xa0167 Abs.\xa01 VwGO"), "regex")
        assert last.id == make_citation_id(Span(47, 57, "§ 64 ArbGG"), "regex")
        assert result.relations == [CitationRelation(first.id, last.id, "ivm", Span(40, 46, "i.V.m."))]

    @pytest.mark.parametrize("separator", [", ", "\x3b "])
    def test_nbsp_leading_section_follows_existing_markers(self, law_extractor, separator):
        text = f"§§ 46 Abs. 1 OWiG{separator}147 Abs.\xa01, 2 StPO. §§ 57 Abs. 2 VwGO, 222 Abs. 1 ZPO, 188 Abs. 2 BGB."
        markers = law_extractor.extract(text)[1]
        assert [m.text for m in markers] == [
            "§§ 46 Abs. 1 OWiG",
            "§§ 57 Abs. 2 VwGO",
            "222 Abs. 1 ZPO",
            "188 Abs. 2 BGB",
            "147 Abs.\xa01",
        ]
        assert [(r.book, r.section) for r in markers[-1].references] == [("stpo", "147")]

    @pytest.mark.parametrize(
        "tail, expected",
        [
            ("147 Abs. 1, 2 StPO", set()),
            ("147 Abs.\xa01 und 2 StPO", set()),
            ("147 Abs.\xa01, 2 Ziff. 3 StPO", set()),
            ("147 Abs.\xa01, 2, 3 Abs. 4 StPO", {"3 Abs. 4 StPO"}),
            ("147 Abs.\xa01, 2\x3b 3 Abs. 4 StPO", {"3 Abs. 4 StPO"}),
        ],
    )
    def test_no_leading_section_without_a_confirmed_nbsp_group(self, tail, expected):
        head = "§§ 46 Abs. 1 OWiG"
        assert _spans(f"{head}, {tail}") == {head} | expected

    def test_nbsp_keeps_leading_and_final_sections(self, law_extractor):
        text = "§§ 3 ZPO, 45, 47 Abs.\xa01, 48 Abs. 1 GKG"
        markers = sorted(law_extractor.extract(text)[1], key=lambda m: m.start)
        assert [(m.text, r.book, r.section) for m in markers for r in m.references] == [
            ("§ 3 ZPO", "zpo", "3"),
            ("45", "gkg", "45"),
            ("47 Abs.\xa01", "gkg", "47"),
            ("48 Abs. 1 GKG", "gkg", "48"),
        ]
        assert all(text[m.start : m.end] == m.text for m in markers)

    @pytest.mark.parametrize("tail", ["708 Nr.\xa01 und 2 ZPO", "708 Ziff.\xa01, 711 ZPO"])
    def test_nbsp_skips_joined_subunits_and_unsupported_qualifiers(self, tail):
        assert _spans(f"§§ 167 VwGO, {tail}") == {"§ 167 VwGO"}

    def test_preserve_existing_ids_and_relation(self):
        text = "§§ 66 Abs. 1 ArbGG, 519, 520 ZPO i.V.m. § 64 ArbGG"
        result = CitationExtractor().extract(text)
        first, bare, added, last = result.citations
        assert first.id == make_citation_id(Span(0, 18, "§§ 66 Abs. 1 ArbGG"), "regex")
        assert last.id == make_citation_id(Span(40, 50, "§ 64 ArbGG"), "regex")
        assert bare.span == Span(20, 23, "519")
        assert bare.id == make_citation_id(bare.span, "regex")
        assert added.span.text == "520 ZPO"
        assert added.id == make_citation_id(Span(25, 32, "520 ZPO"), "regex")
        assert len({c.id for c in result.citations}) == 4
        assert result.relations == [CitationRelation(first.id, last.id, "ivm", Span(33, 39, "i.V.m."))]


@pytest.mark.parametrize(
    "text, numbers",
    [
        ("Art. 1 und 2 GG", ["1", "2"]),
        ("Artikel 12 bis 12b GG", ["12", "12b"]),
        ("Art. 12a und 12 b GG", ["12a", "12b"]),
        ("§§ 2, 3 oder 6 SGB VII", ["2", "3", "6"]),
        ("§§ 1 sowie 2, 3 bzw. 4 BGB", ["1", "2", "3", "4"]),
        ("§§ 86, 86a oder 86b SGB VIII", ["86", "86a", "86b"]),
        ("§§  134, 138 BGB", ["134", "138"]),
        ("§§ 91und 709 ZPO", ["91", "709"]),
        ("§§ 850 f, 850 g und 851 ZPO", ["850f", "850g", "851"]),
        ("§§ 2 bis 4 BGB", ["2", "3", "4"]),
    ],
)
def test_list_connectors_do_not_supply_suffixes(law_extractor, text, numbers):
    (marker,) = law_extractor.extract(text)[1]
    assert marker.text == text
    assert [ref.section for ref in marker.references] == numbers
    citations = CitationExtractor().extract(text).citations
    assert [c.number for c in citations] == numbers
    assert all(c.span == Span(0, len(text), text) for c in citations)


def test_inserted_section_keeps_existing_xml_targets():
    text = "§§ 823 bzw. 831, 847 BGB"
    result = CitationExtractor().extract(text)
    first, added, last = result.citations
    original = make_citation_id(Span(0, len(text), text), "regex")
    assert first.id == last.id == original
    assert added.id != original
    root = ElementTree.fromstring(f"<p>{to_akn_ref(result, text)}</p>")
    assert [(r.get("eId"), r.get("href")) for r in root.iter("ref")] == [
        (original, "/akn/de/act/bgb/~823"),
        (added.id, "/akn/de/act/bgb/~831"),
        (f"{original}_2", "/akn/de/act/bgb/~847"),
    ]


def test_repeated_section_keeps_original_relation():
    text = "§§ 2, 3 oder 3 SGB VII i.V.m. § 4 BGB"
    result = CitationExtractor().extract(text)
    assert [c.number for c in result.citations] == ["2", "3", "3", "4"]
    first, second, added, last = result.citations
    assert first.id == second.id == make_citation_id(first.span, "regex")
    assert added.id not in {first.id, last.id}
    assert RegexLawExtractor().extract(text)[0] == result.citations
    start = text.index("i.V.m.")
    assert result.relations == [CitationRelation(first.id, last.id, "ivm", Span(start, start + 6, "i.V.m."))]


def test_filtering_list_members_keeps_surviving_ids():
    class Filtered(RegexLawExtractor):
        def extract_law_ref_markers(self, content, is_html=False):
            markers = super().extract_law_ref_markers(content, is_html)
            for marker in markers:
                marker.set_references([r for r in marker.references if r.section != "2"])
            return markers

    text = "§§ 2, 3 oder 6, 9 SGB VII"
    citations = CitationExtractor([Filtered()]).extract(text).citations
    assert [c.number for c in citations] == ["3", "6", "9"]
    first, added, last = citations
    assert first.id == last.id == make_citation_id(first.span, "regex")
    assert added.id != first.id


def test_other_matches_do_not_turn_a_recovered_span_into_a_partial_list():
    text = "§§ 3,\xa05 UWG"
    model = LawCitation(span=Span(0, len(text), text), id="existing", source="model", book="uwg", number="5")

    class Combined(RegexLawExtractor):
        def extract(self, text):
            citations, relations = super().extract(text)
            return [*citations, model], relations

    assert CitationExtractor([Combined()]).extract(text).citations == [model]


def test_list_does_not_promote_subunits():
    text = "§§ 1, 3 Abs. 1 oder 2 BGB"
    assert [c.number for c in CitationExtractor().extract(text).citations] == ["1", "3"]


class TestOrdinaryMultiRefsUnchanged:
    """The narrowing must not cost ordinary enumerations."""

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Nach §§ 1, 2 und 3 BGB gilt.", {"§§ 1, 2 und 3 BGB"}),
            ("Nach §§ 664 bis 670 BGB gilt.", {"§§ 664 bis 670 BGB"}),
            ("Nach §§ 305, 307, 308 Nr. 1 BGB gilt.", {"§§ 305, 307, 308 Nr. 1 BGB"}),
            ("Nach §§ 6 und 7 IfSG gilt.", {"§§ 6 und 7 IfSG"}),
        ],
    )
    def test_enumeration_still_matches_whole(self, text, expected):
        assert _spans(text) == expected
