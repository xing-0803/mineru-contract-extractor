#!/usr/bin/env python3
"""Call a MinerU endpoint and extract auditable contract fields.

No third-party packages are required.  Read the optional API token only from
the environment; never include it in output files or console messages.
"""

from __future__ import annotations

import argparse
from collections import Counter
import html
import json
import mimetypes
import os
import re
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_SERVER_URL = ""
DEFAULT_BACKEND = "vlm-http-client"
DEFAULT_FIELD_CONFIG = Path(__file__).parents[1] / "references" / "field_config.json"
CONTRACT_KEYS = (
    "contract_name",
    "contract_number",
    "delivery_address",
    "receiver",
    "account_period",
    "contract_signing_date",
    "effective_date",
    "expiry_date",
    "tax_inclusive_total",
    "currency",
    "payment_method",
    "invoice_type",
    "tax_rate",
)


class MinerUError(RuntimeError):
    pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract evidence-backed distributor, contract, and BOQ fields through MinerU"
    )
    parser.add_argument("input", type=Path, help="PDF file, directory, or ZIP order package")
    parser.add_argument("--output", type=Path, required=True, help="Directory for JSON results")
    parser.add_argument("--base-url", default=os.getenv("MINERU_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--server-url", default=os.getenv("MINERU_SERVER_URL", DEFAULT_SERVER_URL))
    parser.add_argument("--backend", default=os.getenv("MINERU_BACKEND", DEFAULT_BACKEND))
    parser.add_argument("--language", default=os.getenv("MINERU_LANGUAGE", "ch"))
    parser.add_argument("--parse-method", choices=("auto", "ocr", "txt"), default="auto")
    parser.add_argument("--field-config", type=Path, default=DEFAULT_FIELD_CONFIG)
    parser.add_argument("--retry-missing", action="store_true", help="Run a second OCR pass only if required fields are missing")
    parser.add_argument(
        "--verify-boq",
        action="store_true",
        help="Require an independent OCR verification of every commercial BOQ table before risk-ready output",
    )
    parser.add_argument("--normalize-pdf", action="store_true", help="Rewrite PDFs before upload to improve parser compatibility")
    parser.add_argument("--retry-parse-method", choices=("ocr", "auto"), default="ocr")
    parser.add_argument(
        "--chunk-pages",
        type=int,
        default=0,
        help="Parse a PDF in page chunks of this size (0 parses the whole file)",
    )
    parser.add_argument(
        "--chunk-retries",
        type=int,
        default=2,
        help="Retry a failed page chunk this many times before failing the file",
    )
    parser.add_argument("--timeout", type=int, default=180)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    inputs = _pdf_inputs(args.input, args.output / "_order_input")
    if not inputs:
        raise SystemExit("No PDF file found in input")
    token = os.getenv("MINERU_API_TOKEN", "").strip()
    field_config = load_field_config(args.field_config)
    summary: list[dict[str, Any]] = []
    order_contracts: list[dict[str, Any]] = []
    for pdf_path in inputs:
        try:
            upload_path = _normalize_pdf(pdf_path, args.output / "_normalized") if args.normalize_pdf else pdf_path
            response = parse_mineru_in_chunks(upload_path, args, token) if args.chunk_pages else parse_mineru(upload_path, args, token)
            _write_json(args.output / f"{pdf_path.stem}.mineru.json", response)
            text = text_from_result(response)
            extracted = extract_fields(text, pdf_path.name, field_config)
            if args.retry_missing and extracted["review"]["missing_fields"]:
                retry_args = argparse.Namespace(**vars(args))
                retry_args.parse_method = args.retry_parse_method
                missing_keys = [key for key, value in extracted["contract"].items() if not value["value"]]
                retry_response = (
                    parse_mineru_targeted_pages(upload_path, retry_args, token, missing_keys, text)
                    if retry_args.chunk_pages
                    else parse_mineru(upload_path, retry_args, token)
                )
                _write_json(args.output / f"{pdf_path.stem}.retry.mineru.json", retry_response)
                retry_result = extract_fields(text_from_result(retry_response), pdf_path.name, field_config)
                extracted = merge_missing(extracted, retry_result, field_config)
                extracted["review"]["retry"] = {
                    "attempted": True,
                    "parse_method": retry_args.parse_method,
                    "mode": "targeted_pages" if retry_args.chunk_pages else "whole_file",
                    "candidate_pages": retry_response.get("_candidate_pages", []),
                    "remaining_missing_fields": extracted["review"]["missing_fields"],
                }
            if args.verify_boq:
                first_boq_assessment = extracted["review"]["boq_completeness"]
                retry_pages = _boq_retry_pages(first_boq_assessment)
                if retry_pages:
                    boq_args = argparse.Namespace(**vars(args))
                    boq_args.parse_method = "ocr"
                    boq_response = parse_mineru_pages(upload_path, boq_args, token, retry_pages)
                    _write_json(args.output / f"{pdf_path.stem}.boq-review.mineru.json", boq_response)
                    verification = extract_fields(text_from_result(boq_response), pdf_path.name, field_config)
                    extracted["boq"] = merge_boq_rows(extracted["boq"], verification["boq"])
                    assessment = assess_boq_completeness(text, extracted["boq"], verification["boq"])
                    expanded_pages = _expand_boq_retry_pages(upload_path, retry_pages)
                    if assessment["reason"] == "independent_ocr_mismatch" and expanded_pages:
                        expanded_response = parse_mineru_pages(upload_path, boq_args, token, expanded_pages)
                        _write_json(args.output / f"{pdf_path.stem}.boq-expanded-review.mineru.json", expanded_response)
                        verification = extract_fields(
                            text_from_result(boq_response) + "\n\n" + text_from_result(expanded_response),
                            pdf_path.name,
                            field_config,
                        )
                        extracted["boq"] = merge_boq_rows(extracted["boq"], verification["boq"])
                        assessment = assess_boq_completeness(text, extracted["boq"], verification["boq"])
                else:
                    assessment = first_boq_assessment
                extracted["review"]["boq_completeness"] = assessment
                extracted["review"]["boq_retry"] = {
                    "attempted": bool(retry_pages),
                    "parse_method": "ocr",
                    "candidate_pages": retry_pages,
                    "expanded_pages": expanded_pages if retry_pages else [],
                    "status": assessment["status"],
                }
                _apply_boq_completeness(extracted)
            _write_json(args.output / f"{pdf_path.stem}.extracted.json", extracted)
            order_contracts.append(extracted)
            summary.append(
                {
                    "source_file": pdf_path.name,
                    "status": "completed",
                    "text_characters": len(text),
                    "boq_count": len(extracted["boq"]),
                    "review_flag_count": len(extracted["quality_flags"]),
                }
            )
        except MinerUError as error:
            diagnostic = {
                "source_file": pdf_path.name,
                "status": "failed",
                "backend": args.backend,
                "base_url": args.base_url,
                "server_url": args.server_url,
                "error": str(error),
            }
            _write_json(args.output / f"{pdf_path.stem}.diagnostic.json", diagnostic)
            summary.append(diagnostic)
    _write_json(args.output / "summary.json", {"files": summary})
    _write_json(args.output / "order.extracted.json", build_order_result(order_contracts, args.input.name))
    print(json.dumps({"files": summary}, ensure_ascii=False, indent=2))
    return 1 if any(entry["status"] == "failed" for entry in summary) else 0


def parse_mineru(pdf_path: Path, args: argparse.Namespace, token: str) -> dict[str, Any]:
    fields = {
        "lang_list": args.language,
        "backend": args.backend,
        "parse_method": args.parse_method,
        "formula_enable": "true",
        "table_enable": "true",
        "image_analysis": "true",
        "return_md": "true",
        "return_middle_json": "true",
        "return_content_list": "true",
        "return_model_output": "false",
        "return_images": "false",
        "response_format_zip": "false",
        "return_original_file": "false",
        "start_page_id": str(getattr(args, "start_page_id", 0)),
        "end_page_id": str(getattr(args, "end_page_id", 99999)),
    }
    if args.server_url:
        fields["server_url"] = args.server_url
    body, content_type = _multipart(pdf_path, fields)
    headers = {"accept": "application/json", "content-type": content_type}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(args.base_url.rstrip("/") + "/file_parse", data=body, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=args.timeout) as response:
            payload = response.read().decode("utf-8")
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:1000]
        raise MinerUError(f"HTTP {error.code}: {detail}") from error
    except URLError as error:
        raise MinerUError(f"Connection error: {error.reason}") from error
    except TimeoutError as error:
        raise MinerUError(f"Request timeout after {args.timeout}s") from error
    try:
        result = json.loads(payload)
    except json.JSONDecodeError as error:
        raise MinerUError(f"MinerU returned non-JSON: {payload[:500]}") from error
    if not isinstance(result, dict):
        raise MinerUError(f"MinerU returned {type(result).__name__}, expected object")
    if result.get("status") == "failed" or result.get("error"):
        raise MinerUError(str(result.get("error") or result.get("message") or "MinerU parse failed"))
    return result


def parse_mineru_in_chunks(pdf_path: Path, args: argparse.Namespace, token: str) -> dict[str, Any]:
    """Parse complex PDFs in bounded page batches and combine their Markdown."""
    if args.chunk_pages <= 0:
        return parse_mineru(pdf_path, args, token)
    try:
        from pypdf import PdfReader
    except ImportError as error:
        raise MinerUError("--chunk-pages requires pypdf; install it in the skill runtime") from error
    page_count = len(PdfReader(str(pdf_path)).pages)
    chunks: list[dict[str, Any]] = []
    markdown: list[str] = []
    for start in range(0, page_count, args.chunk_pages):
        chunk_args = argparse.Namespace(**vars(args))
        chunk_args.start_page_id = start
        chunk_args.end_page_id = min(start + args.chunk_pages - 1, page_count - 1)
        result: dict[str, Any] | None = None
        last_error: MinerUError | None = None
        for attempt in range(max(0, args.chunk_retries) + 1):
            try:
                result = parse_mineru(pdf_path, chunk_args, token)
                break
            except MinerUError as error:
                last_error = error
                if attempt < max(0, args.chunk_retries):
                    time.sleep(2 * (attempt + 1))
        if result is None:
            raise MinerUError(
                f"Page chunk {chunk_args.start_page_id + 1}-{chunk_args.end_page_id + 1} failed after "
                f"{max(0, args.chunk_retries) + 1} attempts: {last_error}"
            )
        chunks.append(result)
        markdown.append(
            f"<!-- mineru-page-range:{chunk_args.start_page_id + 1}-{chunk_args.end_page_id + 1} -->\n"
            + text_from_result(result)
        )
    return {"md": "\n\n".join(markdown), "_chunk_responses": chunks}


def parse_mineru_targeted_pages(
    pdf_path: Path, args: argparse.Namespace, token: str, missing_keys: list[str], first_pass_text: str
) -> dict[str, Any]:
    """OCR only pages most likely to contain the fields still missing."""
    from pypdf import PdfReader

    page_count = len(PdfReader(str(pdf_path)).pages)

    selected = _candidate_pages(page_count, missing_keys, first_pass_text)
    return parse_mineru_pages(pdf_path, args, token, selected)


def parse_mineru_pages(pdf_path: Path, args: argparse.Namespace, token: str, pages: list[int]) -> dict[str, Any]:
    """OCR a sorted, bounded list of 1-based source pages."""
    responses, markdown = [], []
    selected = sorted(set(pages))
    for page in selected:
        page_args = argparse.Namespace(**vars(args))
        page_args.start_page_id = page - 1
        page_args.end_page_id = page - 1
        result: dict[str, Any] | None = None
        last_error: MinerUError | None = None
        for attempt in range(max(0, args.chunk_retries) + 1):
            try:
                result = parse_mineru(pdf_path, page_args, token)
                break
            except MinerUError as error:
                last_error = error
                if attempt < max(0, args.chunk_retries):
                    time.sleep(2 * (attempt + 1))
        if result is None:
            raise MinerUError(
                f"Targeted page {page} failed after {max(0, args.chunk_retries) + 1} attempts: {last_error}"
            )
        responses.append(result)
        markdown.append(f"<!-- mineru-page-range:{page}-{page} -->\n" + text_from_result(result))
    return {"md": "\n\n".join(markdown), "_chunk_responses": responses, "_candidate_pages": selected}


def _candidate_pages(page_count: int, missing_keys: list[str], first_pass_text: str) -> list[int]:
    """Return sorted 1-based candidate pages for a bounded field verification pass."""
    first_pages = {1, 2}
    last_pages = {page_count}
    pages: set[int] = set()
    for key in missing_keys:
        if key in {"contract_number", "delivery_address", "receiver", "contract_signing_date"}:
            pages.update(first_pages)
        elif key in {"tax_inclusive_total", "currency", "payment_method", "invoice_type", "tax_rate"}:
            pages.update({1, page_count})
        elif key in {"effective_date", "expiry_date"}:
            pages.update(first_pages | last_pages)
        else:
            pages.update(first_pages)
    keyword_map = {
        "tax_inclusive_total": ("\u91d1\u989d", "\u5408\u8ba1", "\u603b\u4ef7"),
        "effective_date": ("\u751f\u6548", "\u6709\u6548\u671f"),
        "expiry_date": ("\u5230\u671f", "\u7ec8\u6b62", "\u6709\u6548\u671f"),
        "payment_method": ("\u4ed8\u6b3e", "\u7ed3\u7b97"),
    }
    for marker in re.finditer(r"<!--\s*mineru-page-range:(\d+)-(\d+)\s*-->(.*?)(?=<!--\s*mineru-page-range:|\Z)", first_pass_text, re.DOTALL):
        start, end, block = int(marker.group(1)), int(marker.group(2)), marker.group(3)
        if any(word in block for key in missing_keys for word in keyword_map.get(key, ())):
            pages.update(range(start, end + 1))
    return sorted(page for page in pages if 1 <= page <= page_count)


def _multipart(pdf_path: Path, fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = f"----MinerUContractExtractor{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend(
            (
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            )
        )
    mime_type = mimetypes.guess_type(pdf_path.name)[0] or "application/pdf"
    chunks.extend(
        (
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="files"; filename="{pdf_path.name}"\r\n'.encode("utf-8"),
            f"Content-Type: {mime_type}\r\n\r\n".encode(),
            pdf_path.read_bytes(),
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        )
    )
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def text_from_result(result: Any) -> str:
    strings: list[str] = []
    _collect_text(result, strings)
    return "\n\n".join(dict.fromkeys(item for item in strings if item.strip()))


def load_field_config(path: Path = DEFAULT_FIELD_CONFIG) -> dict[str, Any]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("contract"), dict):
        raise MinerUError(f"Invalid field configuration: {path}")
    config.setdefault("distributor", {})
    return config


def _collect_text(value: Any, strings: list[str]) -> None:
    if isinstance(value, dict):
        for key in ("md", "markdown", "md_content", "content", "text", "text_content"):
            item = value.get(key)
            if isinstance(item, str):
                strings.append(item)
        for key, item in value.items():
            if key not in {"md", "markdown", "md_content", "content", "text", "text_content", "_chunk_responses"}:
                _collect_text(item, strings)
    elif isinstance(value, list):
        for item in value:
            _collect_text(item, strings)


def extract_fields(text: str, source_file: str, field_config: dict[str, Any] | None = None) -> dict[str, Any]:
    field_config = field_config or load_field_config()
    contract = {key: _empty() for key in CONTRACT_KEYS}
    field_patterns = {
        "contract_name": (r"(?:合同名称|合同名|项目名称)\s*[：:]\s*(?P<value>[^\n\r]{2,120})",),
        "contract_number": (r"(?:合同编号|合同号|协议编号)\s*[：:]\s*(?P<value>[^\n\r]{2,100})",),
        "delivery_address": (r"(?:签收地址|交付地点|交货地点|收货地址|交付地址)\s*[：:]\s*(?P<value>[^\n\r]{2,180})",),
        "receiver": (r"(?:签收人|收货人|收件人)\s*[：:]\s*(?P<value>[^\n\r，,；;]{2,60})",),
        "account_period": (r"(?:账期|付款期限|付款账期)\s*[：:]\s*(?P<value>[^\n\r]{2,160})",),
        "contract_signing_date": (r"(?:合同签署日期|合同签订日期|签署日期|签订日期)\s*[：:]\s*(?P<value>20\d{2}(?:年|[-./])\s*\d{1,2}(?:月|[-./])\s*\d{1,2}(?:日)?)",),
        "effective_date": (r"(?:合同)?生效(?:日期|时间)\s*[：:]\s*(?P<value>20\d{2}(?:年|[-./])\s*\d{1,2}(?:月|[-./])\s*\d{1,2}(?:日)?)",),
        "expiry_date": (r"(?:合同)?(?:到期日期|终止日期|有效期至|截止日期)\s*[：:]\s*(?P<value>20\d{2}(?:年|[-./])\s*\d{1,2}(?:月|[-./])\s*\d{1,2}(?:日)?)",),
        "tax_inclusive_total": (r"(?:合同)?含税(?:总)?金额\s*[：:]?\s*(?P<value>[^\n\r]{2,100})",),
        "currency": (r"(?:币种|货币种类)\s*[：:]\s*(?P<value>人民币|CNY|RMB|美元|USD|欧元|EUR)",),
        "payment_method": (r"(?:付款方式|支付方式|结算方式)\s*[：:]\s*(?P<value>[^\n\r]{2,200})",),
        "invoice_type": (r"(?:发票类型|发票种类|开票类型)\s*[：:]\s*(?P<value>[^\n\r]{2,100})",),
        "tax_rate": (r"(?:税率|增值税率)\s*[：:]?\s*(?P<value>\d+(?:\.\d+)?\s*%)",),
    }
    for field, patterns in field_patterns.items():
        contract[field] = _first_match(text, patterns, field)
    if contract["tax_inclusive_total"]["value"] and not _valid_total(contract["tax_inclusive_total"]["value"]):
        contract["tax_inclusive_total"] = _empty()
    if not contract["contract_name"]["value"]:
        title = _contract_heading(text)
        if title:
            contract["contract_name"] = {"value": title, "evidence": [{"page": None, "text": title, "rule": "contract_heading"}]}
    fallback_patterns = {
        "delivery_address": (r"(?:交付地点|交货地点|收货地点).{0,12}(?:为|：)\s*(?P<value>[^。\n]{6,240})",),
        "receiver": (r"(?:交付地点|交货地点|收货地点).{0,280}?联系人[：:]?\s*(?P<value>[\u4e00-\u9fffA-Za-z·]{2,40})",),
        "account_period": (
            r"(?:验收合格|确认无误|收到发票).{0,100}?(?P<value>\d+个工作日内)",
            r"(?:发货日|交货日|签订日).{0,12}?(?P<value>\d+(?:个工作)?日内)",
        ),
        "contract_signing_date": (r"(?m)^日期[：:]\s*(?P<value>20\d{2}(?:年|[-./])\s*\d{1,2}(?:月|[-./])\s*\d{1,2}(?:日)?)",),
        "invoice_type": (r"(?P<value>增值税专用发票|增值税普通发票|普通发票)",),
        "tax_rate": (
            r"(?:服务)?适用[【\[(]?(?P<value>\d+(?:\.\d+)?\s*%)[】\])]?",
            r"(?:适用.{0,24}?税率|增值税税率).{0,16}?[【\[(]?(?P<value>\d+(?:\.\d+)?\s*%)[】\])]?",
        ),
    }
    for field, patterns in fallback_patterns.items():
        if not contract[field]["value"]:
            contract[field] = _first_match(text, patterns, f"{field}_fallback")
    for field, spec in field_config["contract"].items():
        contract.setdefault(field, _empty())
        if not contract[field]["value"]:
            contract[field] = _first_match(text, (_label_pattern(spec.get("aliases", [])),), field)
    for field in ("delivery_address", "receiver"):
        if _is_delivery_placeholder(field, contract[field]["value"]):
            contract[field] = _empty()
    if contract["tax_inclusive_total"]["value"] and not _valid_total(contract["tax_inclusive_total"]["value"]):
        contract["tax_inclusive_total"] = _empty()
    if not contract["currency"]["value"]:
        contract["currency"] = _first_match(text, (r"(?P<value>人民币|CNY|RMB|美元|USD|欧元|EUR)",), "currency_fallback")
    distributors = _distributors(text, field_config)
    boq = _source_boq(text)
    for item in boq:
        if not _valid_unit_price(item.get("unit_price")):
            item["unit_price"] = None
    if not contract["tax_rate"]["value"]:
        for item in boq:
            tax_rate = item.get("tax_rate")
            if tax_rate and re.fullmatch(r"\d+(?:\.\d+)?%", tax_rate.replace(" ", "")):
                contract["tax_rate"] = {
                    "value": tax_rate,
                    "evidence": [{"page": None, "text": item["evidence"][0]["text"], "rule": "boq_tax_rate"}],
                }
                break
    missing = _review_missing(contract, field_config)
    quality_flags = _quality_flags(contract, text)
    incomplete_boq = sum(1 for item in boq if not item.get("unit_price"))
    if not boq:
        quality_flags.append({"code": "missing_boq", "severity": "review", "message": "No BOQ rows were extracted"})
    elif incomplete_boq:
        quality_flags.append({"code": "missing_boq_unit_price", "severity": "review", "message": f"{incomplete_boq} BOQ rows have no unit price in MinerU output"})
    boq_completeness = assess_boq_completeness(text, boq)
    if boq_completeness["status"] != "pending_verification":
        quality_flags.append(
            {
                "code": "boq_completeness_unverified",
                "severity": "review",
                "message": "BOQ is not verified for downstream risk processing",
            }
        )
    return {
        "source_file": source_file,
        "contract": contract,
        "distributors": distributors,
        "boq": boq,
        "quality_flags": quality_flags,
        "review": {
            "missing_fields": missing,
            "retry_requested": bool(missing),
            "manual_review_required": bool(missing),
            "boq_missing_unit_price_count": incomplete_boq,
            "boq_completeness": boq_completeness,
        },
    }


def merge_missing(first: dict[str, Any], retry: dict[str, Any], field_config: dict[str, Any]) -> dict[str, Any]:
    for key, value in retry["contract"].items():
        if key not in first["contract"] or not first["contract"][key]["value"]:
            first["contract"][key] = value
    if not first["distributors"]:
        first["distributors"] = retry["distributors"]
    if not first["boq"]:
        first["boq"] = retry["boq"]
    missing = _review_missing(first["contract"], field_config)
    first["review"]["missing_fields"] = missing
    first["review"]["manual_review_required"] = bool(missing)
    first["quality_flags"] = retry["quality_flags"]
    return first


def merge_boq_rows(first: list[dict[str, Any]], retry: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append only retry occurrences that exceed the first pass's normalized row multiplicity."""
    merged = list(first)
    first_counts = Counter(_boq_key(item) for item in first)
    retry_counts: Counter[tuple[str, str, str, str]] = Counter()
    for item in retry:
        key = _boq_key(item)
        retry_counts[key] += 1
        if retry_counts[key] > first_counts[key]:
            merged.append(item)
    return merged


def _boq_retry_pages(assessment: dict[str, Any]) -> list[int]:
    return list(assessment.get("retry_pages") or [])


def _expand_boq_retry_pages(pdf_path: Path, initial_pages: list[int]) -> list[int]:
    """After a BOQ mismatch, cover the remaining document pages from the first BOQ candidate onward."""
    if not initial_pages:
        return []
    from pypdf import PdfReader

    page_count = len(PdfReader(str(pdf_path)).pages)
    initial = set(initial_pages)
    return [page for page in range(min(initial), page_count + 1) if page not in initial]


def _apply_boq_completeness(extracted: dict[str, Any]) -> None:
    assessment = extracted["review"].get("boq_completeness", {})
    extracted["quality_flags"] = [
        flag for flag in extracted["quality_flags"] if flag.get("code") != "boq_completeness_unverified"
    ]
    if assessment.get("status") != "verified":
        extracted["quality_flags"].append(
            {
                "code": "boq_completeness_unverified",
                "severity": "block",
                "message": f"BOQ cannot enter risk processing: {assessment.get('reason', 'unknown')}",
            }
        )
        extracted["review"]["manual_review_required"] = True


def _review_missing(contract: dict[str, dict[str, Any]], field_config: dict[str, Any]) -> list[str]:
    return [
        spec.get("display_name", field)
        for field, spec in field_config["contract"].items()
        if spec.get("required", True) and not contract.get(field, _empty())["value"]
    ]


def _label_pattern(aliases: list[str]) -> str:
    labels = [re.escape(alias.strip()) for alias in aliases if alias.strip()]
    if not labels:
        return r"(?!)"
    return r"(?:" + "|".join(labels) + r")\s*[：:]\s*(?P<value>[^\n\r]{1,200})"


def _empty() -> dict[str, Any]:
    return {"value": None, "evidence": []}


def _first_match(text: str, patterns: Iterable[str], rule: str) -> dict[str, Any]:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            value = _clean(match.group("value"))
            if value:
                return {
                    "value": value,
                    "evidence": [{"page": _page_at(text, match.start()), "text": match.group(0), "rule": rule}],
                }
    return _empty()


def _distributors(text: str, field_config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    parties: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    pattern = re.compile(r"(?P<role>甲方|乙方|买方|卖方|供方|需方|供应商|经销商)\s*[：:]\s*(?P<name>[^\n\r]{2,120})")
    matches = list(pattern.finditer(text))
    for position, match in enumerate(matches):
        name = _clean(re.split(r"(?:地址|联系人|电话|开户行|银行账号)\s*[：:]", match.group("name"))[0])
        if not re.search(r"公司|集团|有限|股份|商行", name):
            continue
        key = (match.group("role"), name)
        if key in seen:
            continue
        seen.add(key)
        next_party_start = matches[position + 1].start() if position + 1 < len(matches) else match.start() + 900
        window = text[match.start() : next_party_start]
        party = {
            "role": match.group("role"),
            "name": name,
            "evidence": [{"page": _page_at(text, match.start()), "text": match.group(0), "rule": "party_name"}],
        }
        for key, pattern_text in {
            "certification_identity": r"(?:经销商)?认证身份\s*[：:]\s*(?P<value>[^\n\r，,；;]{2,80})",
            "bank_account": r"(?:银行账号|银行账户|账号)\s*[：:]?\s*(?P<value>\d{12,30})",
            "profit": r"(?:利润(?:率)?|毛利(?:率)?|返利)\s*[：:]?\s*(?P<value>[^\n\r，,；;]{1,80})",
            "contact_address": r"(?:联系地址|地址)\s*[：:]\s*(?P<value>[^\n\r]{2,180})",
            "contact_name": r"(?:联系人|联络人)\s*[：:]\s*(?P<value>[\u4e00-\u9fffA-Za-z·]{2,40})",
            "contact_phone": r"(?:联系电话|联系人电话|电话|手机)\s*[：:]?\s*(?P<value>(?:\+?86[- ]?)?1\d{10}|0\d{2,3}[- ]?\d{7,8})",
            "contact_email": r"(?:联系邮箱|邮箱|Email|E-mail)\s*[：:]?\s*(?P<value>[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})",
        }.items():
            field = _first_match(window, (pattern_text,), key)
            if key == "contact_address" and field["value"]:
                field["value"] = _trim_contact_address(field["value"])
            party[key] = field
        for key, spec in (field_config or {}).get("distributor", {}).items():
            if key not in party or not party[key]["value"]:
                party[key] = _first_match(window, (_label_pattern(spec.get("aliases", [])),), key)
        parties.append(party)
    return parties


def _markdown_boq(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "|" not in line:
            continue
        headers = [_clean(part) for part in line.strip().strip("|").split("|")]
        columns = _boq_columns(headers)
        if not {"product_name", "quantity"}.issubset(columns):
            continue
        start = index + 1
        if start < len(lines) and re.fullmatch(r"[| :\-]+", lines[start].strip()):
            start += 1
        for row_number, row in enumerate(lines[start:], start + 1):
            if "|" not in row:
                break
            cells = [_clean(part) for part in row.strip().strip("|").split("|")]
            if len(cells) < len(headers):
                continue
            item = {key: cells[column] if column < len(cells) else None for key, column in columns.items()}
            if not _valid_quantity(item.get("quantity")):
                continue
            item.setdefault("unit_price", None)
            item["boq_row_type"] = "commercial" if "unit_price" in columns else "technical_configuration"
            if item.get("product_name"):
                item["evidence"] = [{"page": _page_at(text, text.find(row)), "text": row, "rule": "markdown_boq"}]
                item["source_row_id"] = f"m{index}:r{row_number}"
                item["source_serial"] = None
                rows.append(item)
    return rows


def _source_boq(text: str) -> list[dict[str, Any]]:
    """Choose the richer MinerU table representation without double-counting the same source rows."""
    html_rows = _html_boq(text)
    markdown_rows = _markdown_boq(text)
    selected = markdown_rows if len(markdown_rows) > len(html_rows) else html_rows
    return _dedupe_boq(selected)


def _html_boq(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    carried_columns: dict[str, int] | None = None
    carried_serial_column: int | None = None
    for table_index, table_match in enumerate(re.finditer(r"<table.*?</table>", text, flags=re.IGNORECASE | re.DOTALL), 1):
        table = table_match.group(0)
        rows = re.findall(r"<tr.*?</tr>", table, flags=re.IGNORECASE | re.DOTALL)
        columns: dict[str, int] = {}
        serial_column: int | None = None
        saw_header = False
        for row_index, row in enumerate(rows, 1):
            cells = _html_cells(row)
            if not cells:
                continue
            possible_columns = _boq_columns(cells)
            if {"product_name", "quantity"}.issubset(possible_columns):
                columns = possible_columns
                serial_column = _serial_column(cells)
                carried_columns = columns
                carried_serial_column = serial_column
                saw_header = True
                continue
            if not columns and carried_columns:
                columns = carried_columns
                serial_column = carried_serial_column
            if not columns or len(cells) <= columns.get("product_name", 0):
                continue
            name = cells[columns["product_name"]]
            quantity = cells[columns["quantity"]] if columns.get("quantity", -1) < len(cells) else None
            if not name or not _valid_quantity(quantity) or name in {"内容", "型号", "产品名称", "总"}:
                continue
            item = {key: cells[index] if index < len(cells) else None for key, index in columns.items()}
            item.setdefault("unit_price", None)
            item["boq_row_type"] = "commercial" if "unit_price" in columns else "technical_configuration"
            item["evidence"] = [{"page": _page_at(text, table_match.start()), "text": row, "rule": "html_boq"}]
            item["source_row_id"] = f"t{table_index}:r{row_index}"
            item["source_serial"] = (
                _clean(cells[serial_column]) if serial_column is not None and serial_column < len(cells) else None
            )
            items.append(item)
        if not saw_header and not columns:
            carried_columns = None
            carried_serial_column = None
    return items


def _html_cells(row: str) -> list[str]:
    values = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.IGNORECASE | re.DOTALL)
    return [_clean(re.sub(r"<[^>]+>", "", html.unescape(value))) for value in values]


def _dedupe_boq(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in items:
        key = _boq_key(item)
        if item.get("product_name") and key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _serial_column(headers: list[str]) -> int | None:
    for index, header in enumerate(headers):
        if header.strip().lower() in {"no.", "no", "序号", "行号"}:
            return index
    return None


def _boq_key(item: dict[str, Any]) -> tuple[str, str, str, str]:
    unit_price = item.get("unit_price")
    if unit_price and not _valid_unit_price(unit_price):
        unit_price = None
    return tuple(
        re.sub(r"\s+", "", str(value or "")).lower()
        for value in (item.get("product_name"), item.get("product_description"), item.get("quantity"), unit_price)
    )


def _marker_range_at(text: str, position: int) -> tuple[int, int] | None:
    markers = list(re.finditer(r"<!--\s*mineru-page-range:(\d+)-(\d+)\s*-->", text[:position]))
    if not markers:
        return None
    return int(markers[-1].group(1)), int(markers[-1].group(2))


def assess_boq_completeness(
    text: str, boq: list[dict[str, Any]], verification_boq: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Fail closed unless source-table rows and an independent OCR pass agree."""
    inventory = _source_boq(text)
    inventory_keys = Counter(_boq_key(item) for item in inventory)
    extracted_keys = Counter(_boq_key(item) for item in boq)
    missing_rows: list[dict[str, Any]] = []
    remaining = extracted_keys.copy()
    for item in inventory:
        key = _boq_key(item)
        if remaining[key]:
            remaining[key] -= 1
        else:
            missing_rows.append(
                {
                    "source_row_id": item.get("source_row_id"),
                    "source_serial": item.get("source_serial"),
                    "page": item.get("evidence", [{}])[0].get("page"),
                    "key": list(key),
                }
            )
    serials = sorted(
        {int(item["source_serial"]) for item in inventory if str(item.get("source_serial") or "").isdigit()}
    )
    missing_serials = list(range(serials[0], serials[-1] + 1)) if serials else []
    if serials:
        seen_serials = set(serials)
        missing_serials = [serial for serial in missing_serials if serial not in seen_serials]
    retry_pages: set[int] = set()
    for match in re.finditer(r"<table.*?</table>", text, flags=re.IGNORECASE | re.DOTALL):
        if _html_boq(match.group(0)):
            marker = _marker_range_at(text, match.start())
            if marker:
                retry_pages.update(range(marker[0], marker[1] + 1))
    retry_keys = Counter(_boq_key(item) for item in verification_boq or [])
    verification_mismatch = bool(verification_boq is not None and retry_keys != inventory_keys)
    if not inventory:
        status = "blocked"
        reason = "no_commercial_boq_table"
    elif missing_rows or missing_serials:
        status = "blocked"
        reason = "first_pass_row_gap"
    elif verification_boq is None:
        status = "pending_verification"
        reason = "independent_boq_ocr_required"
    elif verification_mismatch:
        status = "blocked"
        reason = "independent_ocr_mismatch"
    else:
        status = "verified"
        reason = "source_inventory_and_independent_ocr_match"
    return {
        "status": status,
        "reason": reason,
        "expected_row_count": len(inventory),
        "extracted_unique_row_count": sum((inventory_keys & extracted_keys).values()),
        "verification_row_count": len(verification_boq) if verification_boq is not None else None,
        "missing_serials": missing_serials,
        "missing_rows": missing_rows,
        "retry_pages": sorted(retry_pages),
    }


def _boq_columns(headers: list[str]) -> dict[str, int]:
    choices = {
        "product_name": ("产品名称", "货物名称", "品名", "名称", "内容", "product name"),
        "product_description": ("产品描述", "规格型号", "产品规格", "型号", "描述", "description"),
        "quantity": ("数量", "采购数量", "数目", "qty", "quantity"),
        "unit_price": ("产品单价", "含税单价", "单价", "价格", "unit price"),
        "tax_rate": ("税率", "增值税率"),
    }
    found: dict[str, int] = {}
    for index, header in enumerate(headers):
        for field, labels in choices.items():
            if field not in found and any(label.lower() in header.lower() for label in labels):
                found[field] = index
    if "quantity" in found and "product_name" not in found:
        for index, header in enumerate(headers):
            normalized = header.lower()
            if any(label in normalized for label in ("物料描述", "设备描述", "物料编码", "型号")):
                found["product_name"] = index
                break
    return found


def _valid_quantity(value: Any) -> bool:
    return bool(value and re.search(r"\d", str(value)))


def _contract_heading(text: str) -> str | None:
    for line in text.splitlines():
        candidate = _clean(line.lstrip("# "))
        if "合同" in candidate and 4 <= len(candidate) <= 120 and "编号" not in candidate:
            return candidate
    return None


def _valid_total(value: str) -> bool:
    return bool(re.search(r"(?:人民币|CNY|RMB|USD|EUR|[¥￥]|元)", value) and re.search(r"\d", value))


def _valid_unit_price(value: Any) -> bool:
    """Accept only a BOQ price cell that carries a numeric monetary value."""
    return isinstance(value, str) and bool(re.search(r"\d", value))


def _is_delivery_placeholder(field: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    normalized = re.sub(r"\s+", "", value)
    if field == "delivery_address":
        return bool(re.fullmatch(r"(?:[/／](?:省|市|区|县|路|街|号|楼|栋|室)?)+[/／，,；;。]*", normalized))
    if field == "receiver":
        return bool(
            re.fullmatch(
                r"[/／，,；;。]*(?:(?:收货人|收件人|联系人|联系电话|身份证号)[:：]?[/／，,；;。]*)*",
                normalized,
            )
        )
    return False


def _page_at(text: str, position: int) -> int | None:
    markers = list(re.finditer(r"<!--\s*mineru-page-range:(\d+)-(\d+)\s*-->", text[:position]))
    return int(markers[-1].group(1)) if markers else None


def _quality_flags(contract: dict[str, dict[str, Any]], text: str) -> list[dict[str, str]]:
    flags = [
        {"code": f"missing_{key}", "severity": "review", "message": f"Missing required field: {key}"}
        for key, value in contract.items()
        if not value["value"]
    ]
    if not text.strip():
        flags.append({"code": "empty_mineru_text", "severity": "error", "message": "MinerU returned no text content"})
    return flags


def _pdf_inputs(input_path: Path, extraction_dir: Path | None = None) -> list[Path]:
    if input_path.is_file():
        if input_path.suffix.lower() == ".pdf":
            return [input_path]
        if input_path.suffix.lower() == ".zip":
            if extraction_dir is None:
                raise ValueError("ZIP input requires an extraction directory")
            _safe_extract_zip(input_path, extraction_dir)
            return sorted(extraction_dir.rglob("*.pdf"))
        return []
    if input_path.is_dir():
        return sorted(item for item in input_path.rglob("*.pdf"))
    return []


def _normalize_pdf(source: Path, destination: Path) -> Path:
    """Rewrite PDF page objects without altering visible content."""
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as error:
        raise MinerUError("--normalize-pdf requires pypdf in the skill runtime") from error
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / source.name
    reader = PdfReader(str(source))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    with target.open("wb") as stream:
        writer.write(stream)
    try:
        normalized_page_count = len(PdfReader(str(target)).pages)
    except Exception as error:
        raise MinerUError(f"Could not reopen normalized PDF: {target.name}") from error
    if normalized_page_count != len(reader.pages):
        raise MinerUError(
            f"Normalized PDF page count changed for {source.name}: {len(reader.pages)} to {normalized_page_count}"
        )
    return target


def _safe_extract_zip(zip_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            target = (destination / member.filename).resolve()
            if not str(target).startswith(str(root) + "\\") and target != root:
                raise MinerUError(f"Unsafe ZIP path: {member.filename}")
        archive.extractall(destination)


def build_order_result(contracts: list[dict[str, Any]], order_source: str) -> dict[str, Any]:
    distributors: dict[str, dict[str, Any]] = {}
    for contract in contracts:
        for party in contract.get("distributors", []):
            name = party.get("name")
            if not name:
                continue
            aggregate = distributors.setdefault(name, {"name": name, "roles": [], "source_files": [], "fields": {}})
            if party.get("role") and party["role"] not in aggregate["roles"]:
                aggregate["roles"].append(party["role"])
            if contract["source_file"] not in aggregate["source_files"]:
                aggregate["source_files"].append(contract["source_file"])
            for key, value in party.items():
                if key in {"role", "name", "evidence"} or not isinstance(value, dict):
                    continue
                if value.get("value") and not aggregate["fields"].get(key, {}).get("value"):
                    aggregate["fields"][key] = {**value, "source_file": contract["source_file"]}
    return {
        "order_source": order_source,
        "contract_count": len(contracts),
        "contracts": contracts,
        "distributors": list(distributors.values()),
        "coverage": [
            {"source_file": item["source_file"], "missing_contract_fields": item.get("review", {}).get("missing_fields", [])}
            for item in contracts
        ],
    }


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" ：:;；|")


def _trim_contact_address(value: str) -> str:
    """Drop a telephone number accidentally captured after an inline address."""
    phone_at_end = r"(?:\+?86[- ]?)?(?:0\d{2,3}[- ]?\d{7,8}|1\d{10})\s*$"
    return _clean(re.sub(r"(?:\s+|(?<=楼))" + phone_at_end, "", value))


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
