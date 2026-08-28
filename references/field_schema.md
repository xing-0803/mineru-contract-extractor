# Contract output schema and field configuration

The script outputs one JSON object per PDF. Each extracted field has `value` and `evidence`; evidence contains the matched MinerU text and the extraction rule. `page` is `null` when the supplied MinerU response does not expose block-level page information.

## Persistent field configuration

`field_config.json` is the skill's reusable field registry. Each `contract` or `distributor` entry has a stable key, a user-facing `display_name`, OCR `aliases`, and a `required` flag. Add fields through `scripts/manage_fields.py`; do not edit a previous extraction JSON to simulate a configured field.

## Contract fields

`contract_name`, `contract_number`, `delivery_address`, `receiver`, `account_period`, `contract_signing_date`, `effective_date`, `expiry_date`, `tax_inclusive_total`, `currency`, `payment_method`, `invoice_type`, `tax_rate`.

## Distributor fields

Each party identified as 甲方、乙方、买方、卖方、供方、需方、供应商或经销商 contains `name`, `certification_identity`, `bank_account`, `profit`, `contact_address`, `contact_name`, `contact_phone`, and `contact_email` where present.

## BOQ fields

Markdown tables with a product-name column and a quantity or unit-price column produce items with `product_name`, `product_description`, `quantity`, `unit_price`, and evidence.

Each row also carries `boq_row_type`: `commercial` when the source table declares a unit-price column, or `technical_configuration` when it declares only configuration/material and quantity. A missing price on a technical configuration row means the source did not provide a price; do not infer one.

## Review rule

`review.missing_fields` contains all configured required contract fields that remain absent. With `--retry-missing`, the script performs a second `parse_method=ocr` request and fills only values that were absent from the first response. Never treat a field as verified solely because it appears in output. Inspect `quality_flags` and the evidence excerpt against the source PDF. A failed MinerU response is a transport failure, not an OCR accuracy result.

When `--verify-boq` is used, `review.boq_completeness` records `expected_row_count`, the matching final row count, independent verification count, missing serials, missing row keys, and retry pages. Only `status: verified` is risk-ready. `pending_verification` or `blocked` must stop downstream BOQ-dependent rules.
