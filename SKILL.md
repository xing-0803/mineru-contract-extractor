---
name: mineru-contract-extractor
description: Build and run evidence-backed Chinese contract OCR review workflows through MinerU. Use when Codex must add user-requested OCR fields to a reusable extraction skill, parse contracts, verify whether required contract or distributor fields and BOQ data were returned, retry a missing-field OCR pass, or produce auditable missing-field reports.
---

# MinerU Contract Extractor

Use this skill as a review layer over MinerU, not as a blind text converter. Persist requested fields in `references/field_config.json`, retain every raw response, and only mark a field accepted when its returned evidence supports it.

## Add requested fields first

When the user asks in conversation to extract a new field, translate the request into a stable name, likely document labels, a scope, and whether absence should fail review. Then execute `manage_fields.py add` before parsing; do not merely describe the command. This is the runtime field-customization mechanism. `skill-creator` is used only when evolving this reusable skill itself, not during each OCR run.

```powershell
python scripts/manage_fields.py add --name "经销商等级" --aliases "经销商等级,授权级别" --scope distributor --optional
python scripts/manage_fields.py add --name "违约金" --aliases "违约金,违约责任金额" --scope contract
```

Use `contract` for document-level values and `distributor` for party-specific values. Use `--optional` only when the field is not mandatory for every contract. Run `python scripts/manage_fields.py list` and show the resulting configuration to the user when their request changes it.

Every configured distributor field is matched against its aliases inside the corresponding party block, so a field added during conversation participates in the next extraction without code changes.

Read [references/field_schema.md](references/field_schema.md) for the output contract and configuration rules.

## Parse, review, retry

1. Treat one ZIP or one directory as one order package. A package may contain multiple contracts; parse every PDF, keep contract-level values isolated, and aggregate only the same distributor/company across contracts. Probe one representative PDF first when changing settings:

   ```powershell
   python scripts/extract_contracts.py C:\contracts\sample.pdf --output C:\contract-results\probe --retry-missing --verify-boq --chunk-pages 5 --normalize-pdf
   ```

2. Inspect `<stem>.extracted.json`:

   - `review.missing_fields` lists required fields still absent.
   - `review.retry` records the second pass when `--retry-missing` ran.
   - `quality_flags` identifies missing or empty output.
   - `evidence` contains the exact MinerU text that supports a value.
   - Treat a BOQ unit price as present only when the extracted cell contains a numeric value. A shifted product category or requirement label is not a price and must remain missing for review.
   - Never send BOQ data to risk logic unless `review.boq_completeness.status` is `verified`. This gate compares the first-pass BOQ inventory with an independent OCR pass; any row-key, row-count, or serial-range mismatch is `blocked`.
   - Treat template placeholders such as `/省/市/区/路/号/` or `/，联系电话：/` as missing delivery data, not as a real address or recipient.

3. If fields remain absent after the OCR retry, return their names and evidence status for manual review. Do not fabricate values or state that the OCR is accurate.

For complex BOQ tables, run two independent extractions and use `scripts/boq_consensus.py` on the two `*.extracted.json` results. Automatically accept only rows present in both runs; send the remaining rows to review.

MinerU has no field-prompt parameter. The retry is therefore a second, OCR-forced pass (`parse_method=ocr`) that merges only values missing from the first pass. With `--chunk-pages`, it selects 1-based candidate pages from the missing-field rules and first-pass page markers, then sends each selected page as its own bounded request; it never reverts to an unsafe whole-file retry. Describe it accurately as a focused verification pass, not as model prompting.

## Batch run

After the probe returns text, parse an order directory or ZIP:

```powershell
python scripts/extract_contracts.py C:\contracts --output C:\contract-results\batch --retry-missing --verify-boq --chunk-pages 5
python scripts/extract_contracts.py C:\orders\order-package.zip --output C:\contract-results\order-package --retry-missing --verify-boq --chunk-pages 5
```

The command writes `order.extracted.json` with all contracts, deduplicated distributors, their cross-contract evidence, and per-contract missing-field coverage. `--normalize-pdf` safely rewrites PDF page objects before upload and should be enabled for contracts that trigger MinerU worker failures. `--chunk-pages 5` sends complex PDFs in ordered five-page batches and combines the returned Markdown before extraction; use it when whole-file requests make the MinerU worker fail. Each chunk is retried twice by default with short serial backoff; change this only with `--chunk-retries`. Field evidence from chunked parsing records the first page of its source range. Never copy contract amount, date, configuration, or number from one contract into another. The transport uses MinerU's synchronous `/file_parse` endpoint with configurable backend, language, remote model server, table, formula, and image-analysis options. Override `MINERU_BASE_URL`, `MINERU_SERVER_URL`, `MINERU_BACKEND`, or `MINERU_LANGUAGE` only for a validated deployment. Read `MINERU_API_TOKEN` only from the environment and never print or serialize it.

## Failure handling

For a failed MinerU request, inspect `<stem>.diagnostic.json` and report the remote error. Fix service availability before evaluating extraction quality. Preserve raw `.mineru.json`, retry `.retry.mineru.json`, and `.extracted.json` in the run output.

## Validate changes

```powershell
python -m unittest discover -s tests -v
```

Add or alter a field rule only when its labels are grounded in returned contract text. Keep `references/field_config.json` as the single source of truth for reusable fields.
