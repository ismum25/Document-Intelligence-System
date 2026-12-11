# Attribution and reuse

Francisco Cruz and Mauro Castelli (2022). *Dataset of personal invoices and receipts including annotation of relevant fields*, version v1. Zenodo.

- Source: https://zenodo.org/records/7213544
- DOI: https://doi.org/10.5281/zenodo.7213544
- License: Creative Commons Attribution 4.0 International (CC BY 4.0), https://creativecommons.org/licenses/by/4.0/
- Authors' image archive: `1_Images.zip`, MD5 `1b7c2c1ebb3e88f5294c5ec785135069`.
- Authors' annotation archive: `2_Annotations_Json.zip`, MD5 `914fd4127ccc16233e6503e786d8574b` (download verified).

Changes made for this subset: selected ten distinct-seller photographs; embedded each original JPEG unchanged in an image-only PDF at an assigned 300 DPI; concatenated those PDFs; normalized dates, decimal separators, capitalization and invoice-number whitespace; added visibly printed header fields and line-item transcriptions with field-level provenance. No invoice text or amounts were redrawn, repaired or generated. Original selected JPEGs and annotation files are preserved unchanged.

Images were fetched as byte ranges from the authors' ZIP archive and checked using its size and per-entry CRC. The Bertrand replacement image was also fetched from the public `HarshvardhanK7271/InvoicesReceiptsPT` mirror and checked against the original archive entry; the bytes agreed. The complete image archive was not downloaded, so its whole-archive MD5 was not independently checked.

Supplemental transcriptions and this packaging are also offered under CC BY 4.0. They were made by Codex, not independently verified human annotators. No author endorsement is implied. Preserve this attribution and record your own changes when redistributing.

## Changes made for DocIntel

- Labels checked against the photographs on 2026-12-11 (all amounts, dates, numbers and
  currencies agree). Added `aliases`: other printed values that are equally correct (trading
  name vs legal name; "Consumidor final" is a placeholder, so a null customer is also right).
- `combined/ten-real-invoices.pdf` is rebuilt from `pdfs/` by `python -m eval.real_pack`.
