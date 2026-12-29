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
§§ 167 Abs. 2 VwGO, 708 Nr. 11, 711 ZPO
§§ 52 Abs. 1; 53 Abs. 2 Nr. 1; 63 Abs. 2 GKG
§ 6 Abs. 5 Satz 1 LBO
§§ 80 a Abs. 3, 80 Abs. 5 VwGO
§ 1 Satz 2 SbStG
§ 2 BGB
§ 2 Nr 1 BGB
§ 6 Abs. 2 S. 2 ZWStS

```

The default regex engine retries missed § and §§ citations containing
nonbreaking spaces (U+00A0). It requires a recognized book abbreviation
and a complete match with ordinary spaces. The returned span keeps the
original text and offsets. For example, in `§§ 40, 47 Abs. 1 und 3, 52 Abs. 2 GKG`
with nonbreaking spaces, recovery returns sections 40, 47 and 52. After a
qualifier, a later number must have its own `Abs.` or `Absatz` to count as a
section. This can leave genuine sections out of the result.

The extractor adds recovered citations after resolving existing citations and
relations. It skips occupied spans and does not infer links or validate whether
a section exists. Each recovered section gets a distinct, deterministic ID,
even when several sections share one span. Existing IDs stay unchanged,
including shared IDs on previously recognized groups.

## Case Law

```
Um der daraus erwachsenden Gefahr von Fehlentscheidungen des Verbrauchers zu begegnen, wird ihm ein Widerrufsrecht eingeräumt (vgl. BGH, Urteil vom 19. März 2003 - VIII ZR 295/01, BGHZ 154, 239, 242 f. zu § 3 FernAbsG; Urteil vom 30. November 2010 - VIII ZR 337/09, BGHZ 187, 268 Rn. 23; Urteil vom 12. November 2015 - I ZR 168/14, WM 2016, 968 Rn. 30)

```