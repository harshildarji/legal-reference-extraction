# Citation Styles

The following citation styles are supported and (should be) check with unit tests:

## Legislation

```
§ 3d AsylG
§ 123 VwGO
§§ 3, 3b AsylG
§ 77 Abs. 1 Satz 1, 1. Halbsatz AsylG
§ 3 Abs. 1 AsylG
§ 77 Abs. 2 AsylG
§ 113 Abs. 5 Satz 1 VwGO
§ 3 Abs. 1 Nr. 1 i.V.m. § 3b AsylG
§ 3a Abs. 1 und 2 AsylG
§§ 154 Abs. 1 VwGO
§ 83 b AsylG
§ 167 VwGO iVm §§ 708 Nr. 11, 711 ZPO
§ 167 VwGO i.V.m. §§ 708 Nr. 11, 711 ZPO
§§ 66 Abs. 1 ArbGG, 519, 520 ZPO
§§ 52 Abs. 1; 53 Abs. 2 Nr. 1; 63 Abs. 2 GKG
§ 6 Abs. 5 Satz 1 LBO
§§ 80 a Abs. 3, 80 Abs. 5 VwGO
§ 1 Satz 2 SbStG
§ 2 BGB
§ 2 Nr 1 BGB
§ 6 Abs. 2 S. 2 ZWStS

```

In numeric lists, the regex engine checks the book's unit before correcting
a number that includes the first letter of a connector. For example,
`Artikel 12 bis 12b GG` yields `12` and `12b`. For §§ lists this correction
requires a single book and no qualifiers or ranges. In such lists the
engine also fills in skipped numbers in their original order. For example,
`§§ 2, 3 oder 6 SGB VII` returns `2`, `3` and `6` on the same span.

The default regex engine retries missed § and §§ citations containing
nonbreaking spaces (U+00A0). It requires a recognized book and a
complete match with ordinary spaces. The returned span keeps the
original text and offsets. For example, in `§§ 40, 47 Abs. 1 und 3, 52 Abs. 2 GKG`
with nonbreaking spaces, recovery returns sections 40, 47 and 52. After a
qualifier, a later number must have its own `Abs.` or `Absatz` to count as a
section. This can leave genuine sections out of the result.

Recovery also accepts registered single-word titles ending in `gesetz`,
`gesetzbuch` or `ordnung` at the end of the text, before punctuation or
before a plausible registered abbreviation. For example, in
`§ 1 Sozialgerichtsgesetz (SGG)` with a nonbreaking space after `1`,
the span ends at `Sozialgerichtsgesetz` and the book is `sozialgerichtsgesetz`.

The engine also retries an unclaimed § or §§ citation when one line feed
replaces a space, for example between `167` and `Abs.` in `§ 167 Abs. 2 VwGO`.
The same section checks apply. The book must stay on one line and have at
least three characters. This retry skips blank lines, indentation and breaks
created by removing markup. It keeps the line feed in the returned span.

When the group after a §§ citation names a different book, the regex
engine assigns its leading bare numbers to that book. In
`§§ 66 Abs. 1 ArbGG, 519, 520 ZPO` it returns separate spans for `519`
and `520 ZPO`. Both have `book="zpo"`. Use the structured reference
to identify the book when the span contains only a number.

The engine stops assigning bare numbers at the first qualifier. In
`§§ 66 Abs. 1 ArbGG, 519, 520 Abs. 1 und 3 ZPO` it recovers only `519`
from the second group. In
`§§ 167 Abs. 2 VwGO, 708 Nr. 11, 711 ZPO` it skips the second group.
It can still recover a final section with its own `Abs.` or `Absatz`.

The engine also assigns independently qualified sections to the following
book. In `§§ 123 Abs. 3 VwGO, 920 Abs. 2, 294 Abs. 1 ZPO` it recovers
`920 Abs. 2` under ZPO. This requires a recognized final section and a
complete match for the second group. After the first qualifier, each
later section must have its own `Abs.` or `Absatz`, even after `und`.

A list can continue after repeated qualifiers or compact forms such as
`Abs.2` when the first group parses consistently. It can also span more
than two book codes. In `§§ 57 Abs. 2 VwGO, 222 Abs. 1 ZPO, 188 Abs. 2 BGB`
the engine recovers both the ZPO and BGB sections. Each further group
must parse in full and name a different registered code from the previous
group. An ambiguous group stops the search.

In `§§ 167 VwGO, 708 Nr. 11, 711 ZPO` with a nonbreaking space after
`Nr.`, the engine recovers `708 Nr. 11` under ZPO and leaves `711`
unassigned. The first qualified section must parse on its own. A following
`und` can join subunits, so it blocks this retry.

If the full citation with ordinary spaces stops at the first book, the
engine can check the two groups separately. In
`§§ 167 Abs. 1 VwGO, 708 Nr. 10, 711 ZPO` with a nonbreaking space after
`Nr.`, both `§` and `§§` readings of the ZPO group confirm `708`. This
retry requires a registered book code, a comma after the leading section
and no other independently qualified section. A semicolon within that
second group blocks the retry. The engine leaves `711` unresolved.

The extractor adds recovered citations after resolving existing citations and
relations. It skips occupied spans except when completing an existing
list. It does not infer links or validate whether a section exists.
Each recovered section gets a distinct, deterministic ID,
even when several sections share one span. Existing IDs stay unchanged,
including shared IDs on previously recognized groups.

## Case Law

```
Um der daraus erwachsenden Gefahr von Fehlentscheidungen des Verbrauchers zu begegnen, wird ihm ein Widerrufsrecht eingeräumt (vgl. BGH, Urteil vom 19. März 2003 - VIII ZR 295/01, BGHZ 154, 239, 242 f. zu § 3 FernAbsG; Urteil vom 30. November 2010 - VIII ZR 337/09, BGHZ 187, 268 Rn. 23; Urteil vom 12. November 2015 - I ZR 168/14, WM 2016, 968 Rn. 30)

```