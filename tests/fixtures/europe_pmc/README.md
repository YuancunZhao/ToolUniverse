Both files are the verbatim body of
`https://www.ebi.ac.uk/europepmc/webservices/rest/<PMCID>/fullTextXML`,
recorded on 2026-12-02 with HTTP 200. They are test material and are not part
of the installed package, which ships only `src/`.

`PMC10220040_fullTextXML.xml` (123750 bytes, sha256
`74704b24338708e74dc810d5a83ba9a8d6d3430df807d2681065fb0a9a57d01a`) is
Slavotinek, Rego, Sahin-Hodoglugil et al., "Diagnostic yield of pediatric and
prenatal exome sequencing in a diverse population", NPJ Genomic Medicine 2023,
doi 10.1038/s41525-023-00353-0, CC BY 4.0. It has both shapes
`EuropePMC_get_full_text` must tell apart: three tables with real `<table>`
markup, and two `<supplementary-material>` entries whose content is not in the
XML. The supplementary tables are inside `41525_2023_353_MOESM1_ESM.pdf`.

- `Tab1` has 31 body rows and `Tab2` 31. Each has one `<thead>` row, full-width
  section rows of one `<td colspan="3">` or `<td colspan="5">` cell, and
  sub-rows whose first cell starts with an em space (U+2003) to show that they
  belong to the row above. `Tab2` carries `<italic>` and `<sup>` footnote
  markers in its cells.
- `Tab3` has 16 body rows of four cells. Its first column is empty on 13 of
  them, which means "continued from the row above"; dropping empty cells would
  move every value one column left.
- Each table has a `<table-wrap-foot>` with the abbreviations its cells use.
- `MOESM1` ("Supplementary Tables", 1030123 bytes) and `MOESM2` ("Reporting
  Summary") are each a `<media xlink:href>` to a PDF. The body cites
  `MOESM1` 28 times through `<xref rid="MOESM1" ref-type="media">`, with
  labels 1 to 13, S5, S6 and S12. "Supplementary Table 14" is named once, in
  the data-availability note, as plain text with no `<xref>`.

`PMC10220040_default_output_digest.json` is a digest of what the unmodified
tool returned for `pmcid="PMC10220040"` at commit 9b838151: the exact table
and figure entries, and the length and sha256 of each section's text.

`PMC3746050_fullTextXML.xml` (sha256
`78bf959da16e565fea532b7cce96da3ac41d228f784c0d5a63d8ec1658e85c5f`) is Seo,
"Diagnosis of Wilson Disease in Young Children: Molecular Genetic Testing and a
Paradigm Shift from the Laboratory Diagnosis", Pediatr Gastroenterol Hepatol
Nutr 2012;15(4):197, doi 10.5223/pghn.2012.15.4.197, CC BY-NC. It has twelve
`<table-wrap>` entries and not one `<table>`: every table is a
`<graphic xlink:href="pghn-15-197-i001.jpg">` image, and it declares no
supplementary material.

Supplementary files were measured the same day. There is no per-file URL a
program can use:

| locator | result |
|---|---|
| `https://europepmc.org/articles/PMC10220040/bin/41525_2023_353_MOESM1_ESM.pdf` | 403, Cloudflare challenge |
| `https://pmc.ncbi.nlm.nih.gov/articles/instance/10220040/bin/41525_2023_353_MOESM1_ESM.pdf` | 206, but an HTML JS challenge of 1817 bytes |
| `https://pmc.ncbi.nlm.nih.gov/articles/PMC10220040/bin/41525_2023_353_MOESM1_ESM.pdf` | 404 |
| `https://www.ebi.ac.uk/europepmc/webservices/rest/PMC10220040/supplementaryFiles` | 200 `application/zip` |

`PMC10220040` is `hasSuppl: Y`, and its archive was 723773 bytes, sha256
`7dcd4d74b0e936bc87b2b947a113530af7098204bedf749d73b4b011fcd05fd3`, holding six
members: `41525_2023_353_MOESM1_ESM.pdf` (1030123 bytes),
`41525_2023_353_MOESM2_ESM.pdf` (73441), `41525_2023_353_Fig1_HTML.gif` (3735),
`41525_2023_353_Fig1_HTML.jpg` (73986), `41525_2023_353_Fig2_HTML.gif` (3336)
and `41525_2023_353_Fig2_HTML.jpg` (64329). Each `MOESM` name and size equals
the `xlink:href` and `suppdata-size` in the XML. Every `<media>` and
`<graphic>` href in the XML is a member; the `<self-uri>` and `<ext-link>`
targets are not. `PMC3746050` is `hasSuppl: N`, and the same endpoint answered
a truncated body at 90 seconds, then HTTP 500 after 66 seconds. Neither archive
is committed.
