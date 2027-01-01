import importlib.resources
import logging
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from refex.errors import RefExError
from refex.models import Ref, RefMarker, RefType

logger = logging.getLogger(__name__)

# --- Possessive-quantifier-safe sub-patterns -------------------------------
# CPython's possessive quantifiers / atomic groups (added in 3.11) miscompile
# a *bounded* quantifier or group that is immediately followed by a zero-width
# assertion: under ``(?:…)*+`` the engine keeps a partial match even though the
# trailing assertion fails. The two sub-patterns below feed the possessive
# ``ac_*`` alternations and previously relied on exactly that broken behaviour,
# so they are written to avoid it.
#
# Roman-numeral "Absatz" token (e.g. the ``III`` in "§ 5 III BGB"). It must NOT
# swallow the leading I/V/X of a following book code (the ``V`` of ``VwGO``).
# The intuitive ``[IXV]{1,3}(?!\w)`` reads correctly but, under ``*+``, keeps
# its "V" partial — leaving only ``wGO`` and mis-resolving the book code (here:
# to "GO"). Matching an explicit numeral list followed by a *consumed*
# delimiter sidesteps the miscompilation while preserving intent.
_ROMAN_NUM_TOKEN = r"(?:VIII|VII|XIII|XIV|XII|XI|IX|VI|IV|III|II|XX|XV|XL|V|X|I)[ \xa0.,;]"

# "Inter-content up to i.V.m. / iVm" for the conjunction pattern. The natural
# ``(?:(?!i\.V\.m\.|iVm)(?:<token>))*+`` is likewise miscompiled — the leading
# negative lookahead is ignored, so the loop swallows the very ``i.V.m.`` the
# next group must capture, and the pattern matches nothing (zero i.V.m.
# relations extracted). A tempered greedy single-character class compiles
# correctly and is linear (ReDoS-safe). Character coverage mirrors the token
# set it replaces: digits, lowercase, the uppercase letters used by
# Abs/Satz/Halbsatz/Nr and roman numerals (A,S,H,N,I,X,V), plus ``. , ;`` and
# whitespace.
_IVM_SAFE = r"(?:(?!i\.V\.m\.|iVm)[0-9a-zASHNIXV.,;\s])*"


# Retry only explicit section lists followed by a single book code.
_NBSP_SECTION = r"[1-9][0-9]*[a-z]?"
_NBSP_QUALIFIER = (
    rf"(?:Abs\.|Absatz|Absätze|Satz|Sätze|S\.|Nr\.|Nrn\.|Ziff\.|Ziffer|Alt\.|Halbsatz|Halbs\.) {_NBSP_SECTION}"
    r"|Buchst\. [a-z]|[IVX]{1,5}"
)
_BOOK_END = r"(?=$|[\s.,\x3b:!?)\]])(?!\s+[A-ZÄÖÜ0-9]|\s*[-/][A-ZÄÖÜ])"
_NBSP_CITATION = re.compile(
    rf"(?<![\w§])(?P<sign>§§?) (?P<body>{_NBSP_SECTION}"
    rf"(?:(?:, | und ){_NBSP_SECTION}| (?:{_NBSP_QUALIFIER}))*) "
    r"(?P<book>[A-ZÄÖÜ][a-zA-ZäöüÄÖÜß]+(?: [A-ZÄÖÜ]+)?)" + _BOOK_END
)
_TITLE_LABEL = re.compile(r" +(?:\((\w+)\)|\[(\w+)\]|[-\u2013] *(\w+) *[-\u2013])")
_NBSP_ITEM = re.compile(rf"(?:^|, | und )({_NBSP_SECTION})")
_SECTION_SEPARATOR = r"(?:, | und |\x3b )"
_BOOK_CONTINUATION = re.compile(
    rf"[,\x3b] (?P<body>{_NBSP_SECTION}"
    rf"(?:{_SECTION_SEPARATOR}{_NBSP_SECTION}| (?:{_NBSP_QUALIFIER}))*) "
    r"(?P<book>[A-ZÄÖÜ][a-zA-ZäöüÄÖÜß]{2,}(?: [A-ZÄÖÜ]+)?)" + _BOOK_END
)
_HEAD_SECTION = r"[1-9][0-9]*(?: ?[a-z]\b)?"
_CONTINUATION_HEAD = re.compile(
    rf"{_HEAD_SECTION}(?:(?:, ?| und ){_HEAD_SECTION}|(?:, ?| und | )(?:{_NBSP_QUALIFIER})(?: [a-z]\b)?)*"
)


# Restrict section corrections to single-book lists without qualifiers or ranges.
_LIST_NUMBER = r"[0-9]+(?:\s?[a-z](?!\w))?"
_SECTION_LIST = re.compile(rf"{_LIST_NUMBER}(?:\s*(?:,|und|oder|sowie|bzw\.)\s*{_LIST_NUMBER})+")
_LIST_CONNECTOR = re.compile(r"(?:und|bis|oder|sowie|bzw\.)\s+[0-9]")


def _list_number(match: re.Match, verified: bool) -> str:
    """Discard a suffix only when it starts a connector in a verified numeric list."""
    number = match["sect"]
    if verified and number[-1].isalpha() and _LIST_CONNECTOR.match(match.string, match.end("sect") - 1):
        return number[:-1].rstrip()
    return number


# Track whole marker UUIDs, individual list entries and (span, citation ID)
# pairs per call. These keys survive copies made by delegating extractors.
_recovery: ContextVar[set[object] | None] = ContextVar("recovery", default=None)


@contextmanager
def _track_recovery() -> Iterator[set[object]]:
    """Isolate recovery across nested and concurrent extractor calls."""
    matches: set[object] = set()
    token = _recovery.set(matches)
    try:
        yield matches
    finally:
        _recovery.reset(token)


def _record_recovery(keys: Iterable[object]) -> None:
    active = _recovery.get()
    if active is not None:
        active.update(keys)


def _section_keys(marker: RefMarker) -> Iterator[tuple[object, str, int]]:
    """Key repeated numbers by occurrence so filtering other sections cannot shift their IDs."""
    seen = Counter()
    for ref in marker.get_references():
        if ref.ref_type != RefType.LAW:
            continue
        seen[ref.section] += 1
        yield marker.uuid, ref.section, seen[ref.section]


def _complete_section_list(marker: RefMarker, body: str, book: str, positions: list[int]) -> None:
    """Fill gaps in a verified list only if all existing sections agree at their printed positions."""
    matches = list(re.finditer(_LIST_NUMBER, body))
    if len(matches) <= len(positions):
        return

    start = marker.text.index(body)
    numbers = {start + m.start(): Ref.init_law(book, m[0]) for m in matches}
    if [numbers.get(pos) for pos in positions] != marker.references:
        return

    marker.set_references(list(numbers.values()))
    _record_recovery(key for pos, key in zip(numbers, _section_keys(marker)) if pos not in positions)


def _explicit_sections(body: str) -> list[str]:
    """After a qualifier, require a new Absatz to distinguish sections from subunits."""
    sections = []
    qualified = False
    last = 0
    for item in _NBSP_ITEM.finditer(body):
        if item.start() != last:
            qualified = True
        last = item.end()
        if not qualified or body.startswith((" Abs. ", " Absatz "), last):
            sections.append(item[1])
    return sections


def _apply_mask_intervals(content: str, intervals: list[tuple[int, int]]) -> str:
    """Apply ``(start, end)`` mask intervals to ``content`` in one pass (§7/#10).

    Replaces each ``content[s:e]`` with ``'_' * (e - s)``.  Overlapping or
    out-of-order intervals are handled by sorting and merging first.  For N
    intervals this is O(len(content) + N log N), versus the previous
    O(N × len(content)) from per-marker ``RefMarker.replace_content_with_mask``
    calls inside each extraction phase.
    """
    if not intervals:
        return content

    sorted_iv = sorted(intervals)
    # Merge overlaps so the O(len) walk below is correct even when two
    # phases would have produced overlapping masks (shouldn't happen with
    # the current patterns, but defensive).
    merged: list[tuple[int, int]] = []
    cur_s, cur_e = sorted_iv[0]
    for s, e in sorted_iv[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            merged.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    merged.append((cur_s, cur_e))

    out: list[str] = []
    last = 0
    for s, e in merged:
        if s > last:
            out.append(content[last:s])
        out.append("_" * (e - s))
        last = e
    if last < len(content):
        out.append(content[last:])
    return "".join(out)


class DivideAndConquerLawRefExtractorMixin:
    """
    Extractor for law references (citations of legislation). Each law is identified by a section (§, consisting of
    numbers and letters) and the corresponding code as abbreviation or full name (BGB, Bürgerliches Gesetzbuch).

    We distinguish between single references (one marker => one law, e.g. § 1 ABC) and multi references (one marker =>
    multiple laws, e.g. §§ 1,2-5 ABC).

    Example citations:

    § 7 Abs. 1 S. 2 MilchSoPrG
    § 25 SGB VIII
    § 40 des Verwaltungsverfahrensgesetzes
    § 433 Abs. 1 S. 1 BGB

    """

    # Used when reference has only section but no book
    # (citations within a law book to other sections, § 1 AB -> § 2 AB)
    law_book_context = None
    _compiled_patterns: dict | None = None

    #: Widest "§§ X bis Y" span that is expanded section by section.
    #:
    #: Real block citations do get wide -- "§§ 253 bis 591 ZPO" (339 sections,
    #: Book 2) and "§§ 704 bis 959 ZPO" (256) are genuine -- so the cap sits
    #: well above them. Beyond it the span is a misread rather than a citation:
    #: table-of-contents markup places a section number next to an unrelated
    #: number, producing spans such as "§§ 154 bis 16617" against a code with
    #: roughly 200 sections. Over the cap only the endpoints are emitted.
    MAX_RANGE_EXPANSION = 500

    # B6: default_law_book_codes as class constant (immutable reference list)
    default_law_book_codes = [
        "AsylG",
        "BGB",
        "GG",
        "VwGO",
        "GkG",
        "stbstg",
        "lbo",
        "ZPO",
        "LVwG",
        "AGVwGO SH",
        "BauGB",
        "BauNVO",
        "ZWStS",
        "SbStG",
        "StPO",
        "TKG",
        "SG",
        "SGG",
        "SGB X",
    ]

    # B5: pre-compiled book regex pattern (built once per init)
    _book_ref_regex: str | None = None

    # All text non-word symbols
    _default_word_delimiter = r"\s|\.|,|;|:|!|\?|\(|\)|\[|\]|\"|'|<|>|&"

    # B7: feature flag — use precise code list (True) or generic pattern (False).
    # Can be overridden per-instance, or via env var REFEX_PRECISE_BOOK_REGEX=0 for
    # A/B measurement against the generic pattern.
    use_precise_book_regex: bool = True

    def __init__(self):
        env_flag = os.environ.get("REFEX_PRECISE_BOOK_REGEX")
        if env_flag is not None:
            self.use_precise_book_regex = env_flag not in ("0", "false", "False", "")

        # B6: instance-level copy, not shared class state
        self._law_book_codes: list[str] = list(self.default_law_book_codes)
        # E2 — per-code default_unit hint ("article", "paragraph", or missing).
        # Populated from the optional second tab-separated column in
        # ``law_book_codes.txt``.  Keys are lower-cased to match the canonical
        # ``Ref.book`` value (``LawRefMixin.clean_book`` lower-cases books).
        self._book_unit_hints: dict[str, str] = {}

        # B7: load full code list from bundled data file
        if self.use_precise_book_regex:
            file_codes, file_hints = self._load_book_codes_from_file()
            # Merge: file codes + default codes (no duplicates)
            seen = {c.lower() for c in self._law_book_codes}
            for code in file_codes:
                if code.lower() not in seen:
                    self._law_book_codes.append(code)
                    seen.add(code.lower())
            self._book_unit_hints.update(file_hints)

        # B5: pre-compile the book regex once
        self._book_ref_regex = self._build_law_book_ref_regex(self._law_book_codes)
        # E3: pre-compile the book-finding alternation used per-marker inside
        # the multi-ref loop (was a string pattern re.finditer'd per marker).
        self._book_pattern_re: re.Pattern = re.compile(self._book_ref_regex)

    @staticmethod
    def _load_book_codes_from_file() -> tuple[list[str], dict[str, str]]:
        """Load law book codes from the bundled data file.

        Returns ``(codes, unit_hints)``.  Each line is ``<code>`` or
        ``<code>\\t<unit>`` where ``<unit>`` is ``article`` or ``paragraph``.
        Lines without a tab are treated as unit-less (hint omitted).
        """
        data_files = importlib.resources.files("refex") / "data"
        code_path = data_files / "law_book_codes.txt"
        codes: list[str] = []
        hints: dict[str, str] = {}
        try:
            with importlib.resources.as_file(code_path) as path:
                with open(path) as f:
                    for raw in f:
                        line = raw.rstrip("\n")
                        if not line.strip():
                            continue
                        parts = line.split("\t", 1)
                        code = parts[0].strip()
                        if not code:
                            continue
                        codes.append(code)
                        if len(parts) == 2:
                            unit = parts[1].strip().lower()
                            if unit in ("article", "paragraph"):
                                hints[code.lower()] = unit
        except FileNotFoundError:
            logger.warning("law_book_codes.txt not found, using defaults only")
        return codes, hints

    def get_unit_hint(self, book_code: str | None) -> str | None:
        """Return the authoritative default unit for ``book_code`` (E2).

        ``book_code`` comparison is case-insensitive.  Returns ``None`` when
        the data file has no annotation for this code — callers should fall
        back to their text-prefix heuristic.
        """
        if not book_code:
            return None
        return self._book_unit_hints.get(book_code.lower())

    @property
    def law_book_codes(self) -> list[str]:
        return self._law_book_codes

    @law_book_codes.setter
    def law_book_codes(self, codes: list[str] | None):
        self._law_book_codes = list(codes) if codes else list(self.default_law_book_codes)
        self._book_ref_regex = self._build_law_book_ref_regex(self._law_book_codes)
        # E3: keep the per-marker book-finding pattern in sync
        self._book_pattern_re = re.compile(self._book_ref_regex)
        # B5: pre-compile all regex patterns that use the book pattern
        self._compiled_patterns: dict[str, re.Pattern] | None = None

    def _precompile_patterns(self) -> dict[str, re.Pattern]:
        """Pre-compile all regex patterns that use the book OR-list.

        This avoids re-compiling the ~20KB book pattern on every extraction call.
        All patterns use the plain-text section sign (``§``); the HTML path
        builds its own patterns inline because ``section_sign`` changes to
        ``&#167;``.
        """
        section_sign = "§"
        sect_space = r"\s"
        # Exclude article-only books from section recovery.
        self._nbsp_codes = {
            spelling
            for code in self._law_book_codes
            if sum(c.isupper() for c in code.partition(" ")[0]) >= 2 and self.get_unit_hint(code) != "article"
            for spelling in (code, code.upper())
        }

        self._nbsp_titles = {
            code
            for code in self._law_book_codes
            if re.fullmatch(r"[A-ZÄÖÜ][a-zäöüß]+(?:gesetz|gesetzbuch|ordnung)", code)
            and self.get_unit_hint(code) != "article"
        }

        bp = self._book_ref_regex
        wd = self._default_word_delimiter
        # End-of-string is a valid terminator: a citation that ends the
        # document has no delimiter after the book code but should still match.
        bla = "(?:(?=" + wd + ")|$)"
        # Possessive variants of the legacy ``ac`` alternation used by patterns
        # whose tail is ``(?P<book>BIG_ALTERNATION)`` or
        # ``(?P<next_book>i\.V\.m\.|iVm)``.
        # Without possessive repetition, an input like
        # "Art. 100, 101, ..., 114." (no book at the end) makes the engine
        # try every split of the comma-list against the ~2000-alternative
        # book pattern, taking many seconds.
        #
        # Two safety adjustments vs. ``ac`` (see ``_ROMAN_NUM_TOKEN`` /
        # ``_IVM_SAFE`` at module scope for why the obvious ``[IXV]{1,3}(?!\w)``
        # and ``(?!i\.V\.m\.|iVm)`` guards can't be used under ``*+``):
        # - the Roman-numeral token must not swallow the leading uppercase of a
        #   following book code (the ``V`` of ``VwGO``);
        # - the ivm-safe inter-content must stop before ``i.V.m.`` / ``iVm`` so
        #   the trailing capture group still has those tokens to match.
        _ac_token = (
            r"[0-9]{1,5}|\.|[a-z]|"
            + _ROMAN_NUM_TOKEN
            + r"|Abs\.|Abs|Satz|Halbsatz|S\.|Nr|Nr\.|Alt|Alt\.|und|bis|,|;|\s"
        )
        ac_book_safe = r"(?:" + _ac_token + r")*+"
        ac_ivm_safe = _IVM_SAFE
        sp = r"(?P<sect>([0-9]+)(\s?[a-z]?))"
        art_sign = r"Art(?:ikel|\.?)"
        art_sect_space = r"\s"
        full_name_suffixes = r"(?:gesetzes|gesetzbuches|gesetzbuch|gesetz|ordnung|verordnung|verfassung)"

        return {
            # Two-phase multi-ref: first match a bounded span of legal-ref
            # characters after §§, then verify it ends with a book code.
            # The character class [0-9a-zäöüA-ZÄÖÜ§ ,;./\-] prevents
            # catastrophic backtracking that occurs with the alternation-based
            # pattern on long comma-separated section lists.
            "multi": re.compile(
                section_sign + section_sign + sect_space + r"[0-9a-zäöüA-ZÄÖÜ§ ,;.\-/]{4,200}?\s(" + bp + ")" + bla
            ),
            "single_book": re.compile(section_sign + sect_space + sp + " (?P<book>" + bp + ")" + bla),
            "single_abs_alt": re.compile(
                section_sign + sect_space + sp + " Abs. ([0-9]+) Alt. ([0-9]+) (?P<book>" + bp + ")" + bla
            ),
            "single_any_book": re.compile(
                section_sign
                + sect_space
                + r"(?P<sect>([0-9]+)(\s?[a-z]?)) "
                + ac_book_safe
                + r"(?P<book>("
                + bp
                + r"))"
                + bla
            ),
            "single_ivm": re.compile(
                section_sign
                + sect_space
                + r"(?P<sect>([0-9]+)(\s?[a-z]?)) "
                + ac_ivm_safe
                + r"(?P<next_book>(i\.V\.m\.|iVm))"
                + bla
            ),
            # Full law name: "§ 40 des Verwaltungsverfahrensgesetzes"
            "full_name": re.compile(
                section_sign
                + sect_space
                + r"(?P<sect>[0-9]+(?:\s?[a-z]?)).{0,80}?\s(?:des|der)\s(?:[a-zäüö][a-zäüöß]+\s)*"
                + r"(?P<book>[A-ZÄÜÖ][A-Za-zÄÜÖäüöß]+?"
                + full_name_suffixes
                + r")"
                + bla
            ),
            # Artikel multi-ref: "Art. 1, 2, 3 GG"
            "art_multi": re.compile(
                art_sign
                + art_sect_space
                + r"(?P<body>[0-9]+(?:\s?[a-z]?)"
                + r"(?:\s*(?:,|;|und|bis)\s+[0-9]+(?:\s?[a-z]?))+)"
                + r"\s+(?P<book>"
                + bp
                + r")"
                + bla
            ),
            # Artikel single ref: "Art. 12 Abs. 1 GG"
            "art_single": re.compile(
                art_sign
                + art_sect_space
                + r"(?P<sect>[0-9]+(?:\s?[a-z]?))\s"
                + ac_book_safe
                + r"(?P<book>"
                + bp
                + r")"
                + bla
            ),
            # Per-marker section splitter for multi-refs: "§§ 1, 2, 3 BGB" →
            # finds each section number and the separator before it.  Was
            # recompiled once per matched multi-marker — now once per
            # extractor instance.
            "multi_ref_sections": re.compile(
                "(?P<sep>"
                + section_sign
                + section_sign
                + r"|,|;|und|bis)"
                + r"\s?(?P<sect>(([0-9]+)\s(?=bis|und)|([0-9]+)\s?[a-z]|([0-9]+)))"
            ),
        }

    def extract_law_ref_markers(self, content: str, is_html: bool = False) -> list[RefMarker]:
        """
        The main extraction method. Takes input content and returns list of extracted reference markers.

        Divide and Conquer:
        - only simple regex
        - replace matches with mask to avoid multiple matches

        :param content: Plain-text or even HTML
        :return: List of reference markers
        """

        markers = self._extract_primary_markers(content, is_html)
        # Keep existing marker positions stable for adapters that assign IDs in list order.
        deferred: list[RefMarker] = []
        if not is_html and "\xa0" in content and "§" in content:
            recovered = self._spaced_markers(content, markers, "\xa0", deferred)
            _record_recovery(m.uuid for m in recovered)
            markers.extend(recovered)
        if not is_html and markers and "§§" in content:
            continuations = self._book_continuations(content, markers, deferred)
            _record_recovery(m.uuid for m in continuations)
            markers.extend(continuations)
        if deferred:
            _record_recovery(m.uuid for m in deferred)
            markers.extend(deferred)
        if not is_html and "\n" in content and "§" in content:
            wrapped = self._spaced_markers(content, markers, "\n")
            _record_recovery(m.uuid for m in wrapped)
            markers.extend(wrapped)
        return markers

    def _parse_continuation_section(self, item: str, book: str) -> RefMarker | None:
        """Accept an item only if it parses as one complete section of the following book."""
        probe = f"§ {item} {book}"
        parsed = self._extract_primary_markers(probe)
        if len(parsed) != 1 or parsed[0].text != probe:
            return None
        if parsed[0].references != [Ref.init_law(book, item.split()[0])]:
            return None
        return parsed[0]

    def _matches_section_prefix(self, group: str, expected: list[Ref]) -> bool:
        """Require one complete ordinary-space match with the same books and sections through the candidate."""
        parsed = self._extract_primary_markers(group)
        return len(parsed) == 1 and parsed[0].text == group and parsed[0].references[: len(expected)] == expected

    def _matches_leading_section(self, head: re.Match, tail: re.Match, first: RefMarker, marker: RefMarker) -> bool:
        """Require both the single-section and list readings to confirm the same leading section."""
        body, book = tail["body"], tail["book"]
        # The subunit check only handles commas and "und" within one book.
        if "\x3b" in body or _explicit_sections(body) != [marker.references[0].section]:
            return False
        return (
            self._matches_section_prefix(head[0], first.references)
            and self._matches_section_prefix(f"§§ {body} {book}", marker.references)
            and self._parse_continuation_section(body, book) is not None
        )

    def _matches_continuation_list(self, tail: re.Match) -> bool:
        """Require a complete parse of the following book's list, excluding possible subunits."""
        body = tail["body"]
        numbers = [item.split()[0] for item in re.split(_SECTION_SEPARATOR, body)]
        if _explicit_sections(body) != numbers:
            return False
        group = f"§§ {body} {tail['book']}"
        parsed = self._extract_primary_markers(group)
        expected = [Ref.init_law(tail["book"], number) for number in numbers]
        return len(parsed) == 1 and parsed[0].text == group and parsed[0].references == expected

    def _is_nbsp_title(self, match: re.Match) -> bool:
        """Require a registered title ending at punctuation, end of text or a plausible abbreviation."""
        book = match["book"]
        if book not in self._nbsp_titles:
            return False
        end = match.end()
        if end == len(match.string) or match.string[end] in ".,:!?)\x3b]":
            return True

        label = _TITLE_LABEL.match(match.string, end)
        if not label:
            return False
        code = label[label.lastindex]
        if code not in self._nbsp_codes:
            return False
        # The registry has no alias mapping. Require the same initial and letters in order.
        code = code.casefold()
        letters = iter(book.casefold())
        return next(letters) == code[0] and all(c in letters for c in code[1:])

    def _extended_head_book(self, text: str, start: int, first: RefMarker) -> str | None:
        """Accept a complex §§ head only if its syntax and ordinary-space parse agree with the first marker."""
        if not first.references or not text.startswith("§§ ", start):
            return None
        if start and (text[start - 1].isalnum() or text[start - 1] in "_§"):
            return None
        book = first.references[0].book
        if not book or any(ref.book != book for ref in first.references):
            return None
        name_start = first.end - len(book)
        code = text[name_start : first.end]
        if code not in self._nbsp_codes or code.lower() != book or text[name_start - 1] != " ":
            return None
        # Allow compact qualifiers such as Abs.2 without treating dates as section lists.
        body = re.sub(r"(?<=[a-zA-Z])\.(?=\d)", ". ", text[start + 3 : name_start - 1])
        if not _CONTINUATION_HEAD.fullmatch(body):
            return None
        head = text[start : first.end]
        parsed = self._extract_primary_markers(head)
        if len(parsed) != 1 or parsed[0].start > 1 or parsed[0].end != len(head):
            return None
        refs = parsed[0].references
        if refs[: len(first.references)] != first.references or any(ref.book != book for ref in refs):
            return None
        return book

    def _continuation_group(self, tail: re.Match, text: str, unclaimed: str) -> list[RefMarker]:
        """Recover an entire unclaimed group or stop before an ambiguous or incomplete list."""
        base = left = tail.start("body")
        if text[base : tail.end()] != unclaimed[base : tail.end()]:
            return []
        separators = list(re.finditer(_SECTION_SEPARATOR, tail["body"]))
        if separators and not self._matches_continuation_list(tail):
            return []
        group = []
        for separator in [*separators, None]:
            stop = base + separator.start() if separator else tail.end("body")
            marker = self._parse_continuation_section(tail.string[left:stop], tail["book"])
            if not marker:
                return []
            end = stop if separator else tail.end()
            marker.start, marker.end, marker.text = left, end, text[left:end]
            group.append(marker)
            if separator:
                left = base + separator.end()
        return group

    def _book_continuations(self, text: str, markers: list[RefMarker], deferred: list[RefMarker]) -> list[RefMarker]:
        """Recover adjacent book groups, deferring new sections to preserve existing marker order."""
        if self.law_book_context is not None or not self.use_precise_book_regex:
            return []
        normalized = text.replace("\xa0", " ")
        recovered = []
        bare = []
        qualified_sections = []
        additional = []
        sequences = []
        leading_sections = []
        unclaimed = None
        for first in markers:
            tail = _BOOK_CONTINUATION.match(normalized, first.end)
            if not tail:
                continue
            # The single-section pass can start at the second section sign.
            start = first.start if first.text.startswith("§§") else first.start - 1
            if start < 0 or not normalized.startswith("§§", start):
                continue
            if unclaimed is None:
                unclaimed = _apply_mask_intervals(text, [(m.start, m.end) for m in markers])
            head = _NBSP_CITATION.match(normalized, start)
            if not head or head.end() != first.end or head["book"] not in self._nbsp_codes:
                if previous := self._extended_head_book(normalized, start, first):
                    sequences.append((previous, tail))
                continue
            if not first.references or any(ref.book != head["book"].lower() for ref in first.references):
                continue
            book = tail["book"]
            is_title = book not in self._nbsp_codes
            if is_title and ("\xa0" not in text[start : tail.end()] or not self._is_nbsp_title(tail)):
                continue
            if book.lower() == head["book"].lower():
                continue

            left, right = tail.start("body"), tail.end()
            free = text[left:right] == unclaimed[left:right]
            prefix = first.references.copy()
            qualified = False
            pending = []
            for separator in re.finditer(_SECTION_SEPARATOR, tail["body"]):
                end = tail.start("body") + separator.start()
                number = normalized[left:end]
                # After the first qualifier a bare number may refer to another subunit.
                if " " in number:
                    marker = None
                    if not qualified and free and separator[0] != " und " and "\xa0" in text[start:right]:
                        marker = self._parse_continuation_section(number, book)
                    if marker and self._matches_section_prefix(normalized[start:right], prefix + marker.references):
                        marker.start, marker.end, marker.text = left, end, text[left:end]
                        (deferred if is_title else qualified_sections).append(marker)
                    elif (
                        marker
                        and not is_title
                        and left == tail.start("body")
                        and separator[0] == ", "
                        and self._matches_leading_section(head, tail, first, marker)
                    ):
                        marker.start, marker.end, marker.text = left, end, text[left:end]
                        leading_sections.append(marker)
                    else:
                        pending.append((left, end))
                    qualified = True
                elif free and not qualified:
                    marker = RefMarker(text=number, start=left, end=end)
                    marker.set_uuid()
                    marker.set_references([Ref.init_law(book, number)])
                    prefix.extend(marker.references)
                    (deferred if is_title else bare).append(marker)
                left = tail.start("body") + separator.end()

            last = normalized[left : tail.end("body")]
            if qualified and not re.match(rf"{_NBSP_SECTION} (?:Abs\.|Absatz) ", last):
                continue
            marker = self._parse_continuation_section(last, book)
            if marker is None or text[left:right] != unclaimed[left:right]:
                continue
            marker.start, marker.end, marker.text = left, right, text[left:right]
            (deferred if is_title else recovered).append(marker)

            if not free:
                continue
            following = None if is_title else _BOOK_CONTINUATION.match(normalized, right)
            if not pending and not following:
                continue
            if left != tail.start("body") and not self._matches_continuation_list(tail):
                continue
            for start, end in pending:
                marker = self._parse_continuation_section(normalized[start:end], book)
                if marker:
                    marker.start, marker.end, marker.text = start, end, text[start:end]
                    additional.append(marker)
                else:
                    following = None
            if following:
                sequences.append((book.lower(), following))

        # Append new recoveries after full titles to preserve position-based IDs.
        deferred.extend(additional)
        for previous, tail in sequences:
            while tail and tail["book"] in self._nbsp_codes and tail["book"].lower() != previous:
                group = self._continuation_group(tail, text, unclaimed)
                if not group:
                    break
                deferred.extend(group)
                previous = tail["book"].lower()
                tail = _BOOK_CONTINUATION.match(normalized, tail.end())
        deferred.extend(leading_sections)
        return recovered + bare + qualified_sections

    def _spaced_markers(
        self, text: str, existing: list[RefMarker], separator: str, titles: list[RefMarker] | None = None
    ) -> list[RefMarker]:
        """Retry unclaimed sections with ordinary spaces, keeping offsets and optionally deferring full titles."""
        if self.law_book_context is not None or not self.use_precise_book_regex:
            return []
        unclaimed = _apply_mask_intervals(text, [(m.start, m.end) for m in existing])
        if separator not in unclaimed:
            return []

        recovered = []
        # Match against the intact context so a mask cannot create a new boundary.
        normalized = text.replace("\xa0", " ")
        if separator == "\n":
            normalized = normalized.replace("\n", " ")
        # Search for the literal sign first so the lookbehind only runs at possible starts.
        for sign in re.finditer("§", normalized):
            match = _NBSP_CITATION.match(normalized, sign.start())
            if not match:
                continue
            start, end = match.span()
            original = text[start:end]
            if separator not in original or original != unclaimed[start:end]:
                continue
            book = match["book"]
            # Keep book names intact and avoid short codes that can also introduce a court citation.
            if separator == "\n" and (
                original.count("\n") != 1 or "\n" in text[match.start("book") : end] or len(book) < 3
            ):
                continue
            is_title = book not in self._nbsp_codes
            if is_title and not self._is_nbsp_title(match):
                continue
            sections = _explicit_sections(match["body"])
            if len(sections) > 1 and match["sign"] == "§":
                continue

            markers = self._extract_primary_markers(match[0])
            if len(markers) != 1 or markers[0].text != match[0]:
                continue
            marker = markers[0]
            refs = [ref for ref in marker.references if ref.book == book.lower() and ref.section in sections]
            if [ref.section for ref in refs] != sections:
                continue
            marker.start, marker.end, marker.text = start, end, original
            marker.set_references(refs)
            (titles if is_title and titles is not None else recovered).append(marker)
        return recovered

    def _extract_primary_markers(self, content: str, is_html: bool = False) -> list[RefMarker]:
        """Run the original passes without recursively retrying normalized spans."""
        if self.law_book_context is not None:
            return self.extract_law_ref_markers_with_context(content)

        markers = []

        if is_html:
            section_sign = "&#167;"
            word_delimiter = (
                r"\s|\.|,|;|:|!|\?|\(|\)|\[|\]"
                r"|&#8221;|\&#8216;|\&#8217;|&#60;|&#62;|&#38;"
                r"|&rdquo;|\&lsquo;|\&rsquo;|&lt;|&gt;|&amp;"
                r"|\"|'|<|>|&"
            )
        else:
            section_sign = "§"
            word_delimiter = self._default_word_delimiter

        # Use \s for the space after § to handle both regular and non-breaking spaces
        sect_space = r"\s"

        # End-of-string is a valid terminator: a citation that ends the
        # document ("Komplexe Zitate gibt es auch §§ 3, 3b AsylG") has no
        # delimiter after the book code, but should still match.
        book_look_ahead = "(?:(?=" + word_delimiter + ")|$)"
        book_pattern = self._book_ref_regex

        # See ``_precompile_patterns`` and the ``_ROMAN_NUM_TOKEN`` /
        # ``_IVM_SAFE`` module constants for why these variants are shaped this
        # way (possessive book-safe + tempered ivm-safe).
        _any_content_token = (
            r"[0-9]{1,5}|\.|[a-z]|"
            + _ROMAN_NUM_TOKEN
            + r"|Abs\.|Abs|Satz|Halbsatz|S\.|Nr|Nr\.|Alt|Alt\.|und|bis|,|;|\s"
        )
        any_content_book_safe = r"(?:" + _any_content_token + r")*+"
        any_content_ivm_safe = _IVM_SAFE

        # Lazy-init pre-compiled patterns on first use
        if self._compiled_patterns is None:
            self._compiled_patterns = self._precompile_patterns()

        # Use pre-compiled patterns for the plain-text path (HTML path still builds inline)
        if not is_html:
            multi_pattern = self._compiled_patterns["multi"]
        else:
            multi_pattern = re.compile(
                section_sign
                + section_sign
                + sect_space
                + r"[0-9a-zäöüA-ZÄÖÜ§ ,;.\-/]{4,200}\s("
                + book_pattern
                + ")"
                + book_look_ahead
            )

        # E3: pre-compiled book pattern (plain-text path) + pre-compiled
        # per-marker splitter. HTML path still builds its splitter inline
        # because `section_sign` differs.
        if not is_html:
            book_pattern_re = self._book_pattern_re
            ref_pattern = self._compiled_patterns["multi_ref_sections"]
        else:
            book_pattern_re = re.compile(book_pattern)
            ref_pattern = re.compile(
                "(?P<sep>"
                + section_sign
                + section_sign
                + r"|,|;|und|bis)"
                + r"\s?(?P<sect>(([0-9]+)\s(?=bis|und)|([0-9]+)\s?[a-z]|([0-9]+)))"
            )

        multi_mask_iv: list[tuple[int, int]] = []
        for marker_match in multi_pattern.finditer(content):
            marker_text = marker_match.group(0)
            refs: list[Ref] = []

            logger.debug("Multi Match with: %s", marker_text)

            book_positions = {}
            for book_match in book_pattern_re.finditer(marker_text):
                book_positions[book_match.start()] = book_match.group(0)

            if len(book_positions) < 0:
                logger.error("No book found in marker text: %s", marker_text)
                continue

            end_book = marker_match[1]
            body = marker_text[2 * len(section_sign) : -len(end_book)].strip()
            numeric_list = (
                len(book_positions) == 1
                and self.get_unit_hint(end_book) == "paragraph"
                and _SECTION_LIST.fullmatch(body) is not None
            )
            positions = []
            for ref_match in ref_pattern.finditer(marker_text):
                logger.debug("Found ref: %s", ref_match.group())

                if len(book_positions) == 1:
                    book = next(iter(book_positions.values()))
                else:
                    book = None
                    pos = ref_match.start()

                    for bp in book_positions:
                        if bp > pos:
                            book = book_positions[bp]
                            break

                if book is None:
                    logger.error("No book after reference found: %s - %s", ref_match.group(0), marker_text)
                    continue

                if numeric_list:
                    positions.append(ref_match.start("sect"))
                sect = _list_number(ref_match, numeric_list and book == end_book)
                if ref_match.group("sep") == "bis" and len(refs) > 0:
                    from_sect = refs[-1].section

                    if sect.isdigit() and from_sect.isdigit():
                        for between_sect in range(int(from_sect) + 1, int(sect)):
                            refs.append(Ref.init_law(book=book, section=str(between_sect)))

                refs.append(Ref.init_law(book=book, section=sect))

            marker = RefMarker(text=marker_text, start=marker_match.start(), end=marker_match.end())
            marker.set_uuid()
            marker.set_references(refs)

            if len(refs) > 0:
                if numeric_list and book_positions.get(len(marker_text) - len(end_book)) == end_book:
                    _complete_section_list(marker, body, end_book, positions)
                markers.append(marker)
                multi_mask_iv.append((marker.start, marker.end))
            else:
                logger.warning("No references found in marker: %s ", marker_text)
        content = _apply_mask_intervals(content, multi_mask_iv)

        # Single refs — use pre-compiled patterns for plain text
        if not is_html:
            single_patterns = [
                self._compiled_patterns["single_book"],
                self._compiled_patterns["single_abs_alt"],
                self._compiled_patterns["single_any_book"],
                self._compiled_patterns["single_ivm"],
            ]
        else:
            sect_pattern = r"(?P<sect>([0-9]+)(\s?[a-z]?))"
            single_patterns = [
                re.compile(
                    section_sign + sect_space + sect_pattern + " (?P<book>" + book_pattern + ")" + book_look_ahead
                ),
                re.compile(
                    section_sign
                    + sect_space
                    + sect_pattern
                    + " Abs. ([0-9]+) Alt. ([0-9]+) (?P<book>"
                    + book_pattern
                    + ")"
                    + book_look_ahead
                ),
                re.compile(
                    section_sign
                    + sect_space
                    + r"(?P<sect>([0-9]+)(\s?[a-z]?)) "
                    + any_content_book_safe
                    + r"(?P<book>("
                    + book_pattern
                    + "))"
                    + book_look_ahead
                ),
                re.compile(
                    section_sign
                    + sect_space
                    + r"(?P<sect>([0-9]+)(\s?[a-z]?)) "
                    + any_content_ivm_safe
                    + r"(?P<next_book>(i\.V\.m\.|iVm))"
                    + book_look_ahead
                ),
            ]

        markers_waiting_for_book: list[RefMarker] = []

        for pattern in single_patterns:
            single_mask_iv: list[tuple[int, int]] = []
            for marker_match in pattern.finditer(content):
                marker_text = marker_match.group(0)
                if "book" in marker_match.groupdict():
                    book = Ref.clean_book(marker_match.group("book"))
                else:
                    book = None

                ref = Ref.init_law(section=marker_match.group("sect"), book=None)

                marker = RefMarker(text=marker_text, start=marker_match.start(), end=marker_match.end())
                marker.set_uuid()

                if book is not None:
                    ref.book = book
                    marker.set_references([ref])

                    single_mask_iv.append((marker.start, marker.end))
                    markers.append(marker)

                    for waiting in markers_waiting_for_book:
                        if len(waiting.references) == 1:
                            waiting.references[0].book = book
                            single_mask_iv.append((waiting.start, waiting.end))
                            markers.append(waiting)
                    markers_waiting_for_book = []
                else:
                    if marker_match.group("next_book") is not None:
                        marker.set_references([ref])
                        markers_waiting_for_book.append(marker)
                    else:
                        raise RefExError("next_book and book are None")
            content = _apply_mask_intervals(content, single_mask_iv)

        if len(markers_waiting_for_book) > 0:
            logger.warning("Marker could not be assign to book: %s", markers_waiting_for_book)

        # Full law name references: § 40 des Verwaltungsverfahrensgesetzes
        if not is_html:
            full_name_pattern = self._compiled_patterns["full_name"]
        else:
            full_name_suffixes = r"(?:gesetzes|gesetzbuches|gesetzbuch|gesetz|ordnung|verordnung|verfassung)"
            full_name_pattern = re.compile(
                section_sign
                + sect_space
                + r"(?P<sect>[0-9]+(?:\s?[a-z]?)).{0,80}?\s(?:des|der)\s(?:[a-zäüö][a-zäüöß]+\s)*"
                + r"(?P<book>[A-ZÄÜÖ][A-Za-zÄÜÖäüöß]+?"
                + full_name_suffixes
                + r")"
                + book_look_ahead
            )

        full_name_mask_iv: list[tuple[int, int]] = []
        for marker_match in full_name_pattern.finditer(content):
            marker_text = marker_match.group(0)
            book = marker_match.group("book").strip().lower()

            # Strip genitive suffix: "gesetzes" → "gesetz", "gesetzbuches" → "gesetzbuch"
            if book.endswith("gesetzes") or book.endswith("gesetzbuches"):
                book = book[:-2]

            sect = marker_match.group("sect")
            ref = Ref(ref_type=RefType.LAW, book=book, section=Ref.clean_section(sect))

            marker = RefMarker(text=marker_text, start=marker_match.start(), end=marker_match.end())
            marker.set_uuid()
            marker.set_references([ref])

            markers.append(marker)
            full_name_mask_iv.append((marker.start, marker.end))
        content = _apply_mask_intervals(content, full_name_mask_iv)

        # Multi Art refs: "Art. 1, 2, 3 GG" — list of bare numbers separated by , ; und bis
        # Must contain at least one comma/und/bis separator to qualify as multi
        if not is_html:
            art_multi_pattern = self._compiled_patterns["art_multi"]
        else:
            art_sign = r"Art(?:ikel|\.?)"
            art_sect_space = r"\s"
            art_multi_pattern = re.compile(
                art_sign
                + art_sect_space
                + r"(?P<body>[0-9]+(?:\s?[a-z]?)"
                + r"(?:\s*(?:,|;|und|bis)\s+[0-9]+(?:\s?[a-z]?))+)"
                + r"\s+(?P<book>"
                + book_pattern
                + r")"
                + book_look_ahead
            )

        art_multi_mask_iv: list[tuple[int, int]] = []
        for marker_match in art_multi_pattern.finditer(content):
            marker_text = marker_match.group(0)
            book = Ref.clean_book(marker_match.group("book"))
            body = marker_match.group("body")

            refs: list[Ref] = []
            is_article = self.get_unit_hint(book) == "article"
            for sect_match in re.finditer(r"(?P<sect>[0-9]+(?:\s?[a-z]?))", body):
                sect = _list_number(sect_match, is_article).strip()
                if sect:
                    refs.append(Ref.init_law(book=book, section=sect))

            if refs:
                marker = RefMarker(text=marker_text, start=marker_match.start(), end=marker_match.end())
                marker.set_uuid()
                marker.set_references(refs)
                markers.append(marker)
                art_multi_mask_iv.append((marker.start, marker.end))
        content = _apply_mask_intervals(content, art_multi_mask_iv)

        # Single Art ref: "Art. 12 Abs. 1 GG" or "Art 12 GG"
        if not is_html:
            art_single_pattern = self._compiled_patterns["art_single"]
        else:
            art_single_pattern = re.compile(
                art_sign
                + art_sect_space
                + r"(?P<sect>[0-9]+(?:\s?[a-z]?))\s"
                + any_content_book_safe
                + r"(?P<book>"
                + book_pattern
                + r")"
                + book_look_ahead
            )

        art_single_mask_iv: list[tuple[int, int]] = []
        for marker_match in art_single_pattern.finditer(content):
            marker_text = marker_match.group(0)
            book = Ref.clean_book(marker_match.group("book"))
            sect = marker_match.group("sect").strip()

            ref = Ref.init_law(book=book, section=sect)
            marker = RefMarker(text=marker_text, start=marker_match.start(), end=marker_match.end())
            marker.set_uuid()
            marker.set_references([ref])
            markers.append(marker)
            art_single_mask_iv.append((marker.start, marker.end))
        # The art_single_mask_iv isn't consumed further in this method, but the
        # batched apply is kept for consistency with the earlier phases — and
        # cheap when no masks were queued.
        content = _apply_mask_intervals(content, art_single_mask_iv)

        return markers

    def get_law_book_codes(self):
        """Book identifiers to build regex"""
        return self._law_book_codes

    # The leading ``(?![IVXLCDM]+\b)`` rejects a *bare* Roman numeral that would
    # otherwise match because it ends in a suffix letter (``IV``/``XV``/``XIV`` end
    # in ``V``): those are Absatz indicators, not book codes. Real codes whose
    # Roman-looking prefix is followed by more letters (``VwGO`` → ``V`` then ``w``)
    # have no word boundary after the numeral, so they still match.
    _GENERIC_BOOK_PATTERN = r"(?![IVXLCDM]+\b)([A-ZÄÜÖ][-ÄÜÖäüöA-Za-z]{,20})(V|G|O|B)(?:\s([XIV]{1,5}))?"

    def _build_law_book_ref_regex(self, law_book_codes):
        r"""Build regex for the law book part in citation markers.

        B7: When ``use_precise_book_regex`` is True, builds a precise OR-list
        from the actual code list (sorted longest-first to avoid partial matches).
        Falls back to the generic pattern otherwise.
        """
        if len(law_book_codes) < 1:
            raise RefExError("Cannot generate regex, law_book_codes are empty")

        logger.debug("Law book ref with %i books", len(law_book_codes))

        if not self.use_precise_book_regex:
            return self._GENERIC_BOOK_PATTERN

        # Sort codes by length descending so longer codes match first
        # (e.g., "SGB X" before "SG", "BauGB" before "BGB")
        sorted_codes = sorted(law_book_codes, key=len, reverse=True)

        # Escape regex special chars in codes
        escaped = [re.escape(code) for code in sorted_codes]

        # Build OR-list, wrapped in a non-capturing group
        or_list = "|".join(escaped)

        # Include a conservative generic fallback for codes not in the list.
        # Only match words that look like German law abbreviations (end with
        # common suffixes like G, O, V, B or contain these in compound forms).
        return f"(?:{or_list}|{self._GENERIC_BOOK_PATTERN})"

    # Keep old name as alias for backward compat
    def get_law_book_ref_regex(self, law_book_codes, optional=False, group_name=False, to_lower=False):
        if optional:
            raise ValueError("optional=True not supported")
        if group_name:
            raise ValueError("group_name=True not supported")
        return self._build_law_book_ref_regex(law_book_codes)

    def extract_law_ref_markers_with_context(self, content):
        """
        With context = citing law book is known

        § 343 der Zivilprozessordnung
        :param content:
        :return:
        """
        markers = []

        book_code = self.law_book_context
        # Normalize HTML entity for § (ported from legacy law.py)
        search_text = str(content).replace("&#167;", "§")

        def _enumerated_sections(match) -> list[str]:
            """Sections named by a "§§ X <sep> Y" marker.

            The separator decides the shape, and conflating the two was a bug:

            * ``bis`` ("to") is a **range** -- "§§ 664 bis 670" cites all seven
              sections 664..670.
            * ``und`` ("and") names exactly **two** sections. Expanding it as a
              range turned "§§ 627 und 1300" into 674 citations, 672 of which
              were never cited. Production accumulated markers holding 618-862
              rows this way.

            Ranges are also capped. A span wider than
            ``MAX_RANGE_EXPANSION`` is a parser misread rather than a citation:
            law table-of-contents markup puts a section number beside an
            unrelated number, yielding "§§ 154 bis 16617" -- 16,464 sections
            against a code that has roughly 200. Over the cap only the two
            endpoints are emitted, which keeps the citation useful without
            materialising thousands of rows that resolve to nothing.
            """
            start = int(match.group(1))
            separator = match.group(2)
            end = int(match.group(3))

            if separator == "und" or end < start:
                return [str(start), str(end)]

            span = end - start + 1
            if span > self.MAX_RANGE_EXPANSION:
                logger.warning(
                    "Refusing to expand implausible section range %d bis %d "
                    "(%d sections, limit %d); emitting endpoints only. "
                    "Likely a parser misread.",
                    start,
                    end,
                    span,
                    self.MAX_RANGE_EXPANSION,
                )
                return [str(start), str(end)]

            return [str(sect) for sect in range(start, end + 1)]

        def multi_sect(match):
            return _enumerated_sections(match)

        def multi_book(match):
            return [book_code] * len(_enumerated_sections(match))

        patterns = [
            # §§ 664 bis 670  /  §§ 627 und 1300
            {
                "pattern": re.compile("§§ ([0-9]+) (bis|und) ([0-9]+)"),
                "book": multi_book,
                "sect": multi_sect,
            },
            # Anlage 3
            {
                "pattern": re.compile("Anlage ([0-9]+)"),
                "book": lambda match: book_code,
                "sect": lambda match: f"anlage-{int(match.group(1))}",
            },
            # § 1
            {
                "pattern": re.compile(r"§ ([0-9]+)(?:\s(Abs\.|Absatz)\s([0-9]+))?(?:\sSatz\s([0-9]+))?"),
                "book": lambda match: book_code,
                "sect": lambda match: match.group(1),
            },
        ]

        for p in patterns:
            regex = p["pattern"]

            for ref_m in regex.finditer(search_text):
                ref_text = ref_m.group(0)

                ref_ids = []
                books = p["book"](ref_m)
                sects = p["sect"](ref_m)

                if not isinstance(books, str):
                    for key, book in enumerate(books):
                        ref_ids.append(Ref(ref_type=RefType.LAW, book=book, section=sects[key]))
                else:
                    ref_ids.append(Ref(ref_type=RefType.LAW, book=books, section=sects))

                ref = RefMarker(text=ref_text, start=ref_m.start(), end=ref_m.end())
                ref.set_uuid()
                ref.set_references(ref_ids)
                markers.append(ref)

                search_text = (
                    search_text[: ref_m.start()] + ("_" * (ref_m.end() - ref_m.start())) + search_text[ref_m.end() :]
                )

        return markers
