import importlib.util
import json
import tempfile
import zipfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "extract_contracts.py"
SPEC = importlib.util.spec_from_file_location("extract_contracts", SCRIPT)
module = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(module)

PACKAGE_SCRIPT = Path(__file__).parents[1] / "scripts" / "package_open_source.py"
PACKAGE_SPEC = importlib.util.spec_from_file_location("package_open_source", PACKAGE_SCRIPT)
package_module = importlib.util.module_from_spec(PACKAGE_SPEC)
assert PACKAGE_SPEC.loader is not None
PACKAGE_SPEC.loader.exec_module(package_module)


class MinerUContractSkillTests(unittest.TestCase):
    def test_defaults_match_mineru_deployment(self):
        args = module.build_parser().parse_args(["a.pdf", "--output", "out"])
        self.assertEqual("vlm-http-client", args.backend)
        self.assertEqual("http://127.0.0.1:8000", args.base_url)
        self.assertEqual("", args.server_url)
        self.assertEqual("auto", args.parse_method)
        self.assertEqual(0, args.chunk_pages)
        self.assertEqual(2, args.chunk_retries)

    def test_open_source_package_excludes_local_results_and_plans(self):
        files = {path.as_posix() for path in package_module.collect_release_files(SCRIPT.parents[1])}
        self.assertIn("README.md", files)
        self.assertIn("requirements.txt", files)
        self.assertIn("SECURITY.md", files)
        self.assertIn("SKILL.md", files)
        self.assertIn(".github/workflows/tests.yml", files)
        self.assertIn("scripts/extract_contracts.py", files)
        self.assertNotIn("test-results/production-loop-20260828/final-all/order.extracted.json", files)
        self.assertFalse(any(path.startswith("docs/") for path in files))

    def test_chunk_marker_adds_field_evidence_page(self):
        result = module.extract_fields("<!-- mineru-page-range:6-10 -->\n合同编号：A-1", "a.pdf")
        self.assertEqual(6, result["contract"]["contract_number"]["evidence"][0]["page"])

    def test_candidate_pages_use_field_rules_and_keyword_markers(self):
        text = "<!-- mineru-page-range:6-10 -->\n付款与结算"
        self.assertEqual(
            [1, 2, 6, 7, 8, 9, 10, 20],
            module._candidate_pages(20, ["delivery_address", "payment_method", "expiry_date"], text),
        )

    def test_normalize_pdf_preserves_page_count(self):
        from pypdf import PdfReader, PdfWriter

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.pdf"
            normalized_dir = Path(directory) / "normalized"
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            writer.add_blank_page(width=612, height=792)
            with source.open("wb") as stream:
                writer.write(stream)

            normalized = module._normalize_pdf(source, normalized_dir)

            self.assertEqual(2, len(PdfReader(str(normalized)).pages))

    def test_contact_address_removes_trailing_phone_number(self):
        self.assertEqual(
            "上海市长宁区天山西路1068号1幢(D栋)7楼",
            module._trim_contact_address("上海市长宁区天山西路1068号1幢(D栋)7楼 021-60303299"),
        )

    def test_boq_completeness_blocks_missing_serial_row(self):
        text = (
            "<!-- mineru-page-range:6-10 -->"
            "<table><tr><td>No.</td><td>Product Name</td><td>Qty</td><td>Unit Price</td></tr>"
            "<tr><td>1</td><td>A</td><td>1</td><td>10</td></tr>"
            "<tr><td>3</td><td>C</td><td>1</td><td>30</td></tr></table>"
        )
        assessment = module.assess_boq_completeness(text, module._html_boq(text), module._html_boq(text))
        self.assertEqual("blocked", assessment["status"])
        self.assertEqual([2], assessment["missing_serials"])

    def test_boq_completeness_verifies_two_matching_inventories(self):
        text = (
            "<!-- mineru-page-range:6-10 -->"
            "<table><tr><td>No.</td><td>Product Name</td><td>Qty</td><td>Unit Price</td></tr>"
            "<tr><td>1</td><td>A</td><td>1</td><td>10</td></tr>"
            "<tr><td>2</td><td>B</td><td>2</td><td>20</td></tr></table>"
        )
        items = module._html_boq(text)
        assessment = module.assess_boq_completeness(text, items, items)
        self.assertEqual("verified", assessment["status"])
        self.assertEqual(2, assessment["expected_row_count"])
        self.assertEqual([6, 7, 8, 9, 10], assessment["retry_pages"])

    def test_boq_continuation_table_reuses_commercial_header(self):
        text = (
            "<table><tr><td>No.</td><td>Product Name</td><td>Qty</td><td>Unit Price</td></tr>"
            "<tr><td>1</td><td>A</td><td>1</td><td>10</td></tr></table>"
            "<table><tr><td>2</td><td>B</td><td>2</td><td>20</td></tr></table>"
        )
        self.assertEqual(["1", "2"], [item["source_serial"] for item in module._html_boq(text)])

    def test_merge_boq_rows_does_not_duplicate_matching_retry_rows(self):
        first = [{"product_name": "A", "product_description": "X", "quantity": "1", "unit_price": "10"}]
        retry = [{"product_name": "A", "product_description": "X", "quantity": "1", "unit_price": "10"}]
        self.assertEqual(1, len(module.merge_boq_rows(first, retry)))

    def test_technical_configuration_table_is_kept_without_unit_price(self):
        text = (
            "<table><tr><td>Product Name</td><td>Description</td><td>Qty</td></tr>"
            "<tr><td>SSD</td><td>960GB</td><td>2</td></tr></table>"
        )
        item = module._html_boq(text)[0]
        self.assertEqual("technical_configuration", item["boq_row_type"])
        self.assertIsNone(item["unit_price"])

    def test_extracts_required_contract_and_boq_fields(self):
        result = module.extract_fields(
            "合同编号：CY-01\n合同含税总金额：人民币12,000元\n币种：人民币\n"
            "|产品名称|产品描述|数量|产品单价|\n|---|---|---|---|\n|服务器|鲲鹏|2|6000|",
            "a.pdf",
        )
        self.assertEqual("CY-01", result["contract"]["contract_number"]["value"])
        self.assertEqual("人民币", result["contract"]["currency"]["value"])
        self.assertEqual("服务器", result["boq"][0]["product_name"])

    def test_review_reports_missing_configured_field(self):
        config = {
            "version": 1,
            "contract": {
                "contract_number": {"display_name": "合同编号", "aliases": ["合同编号"], "required": True},
                "违约金": {"display_name": "违约金", "aliases": ["违约金"], "required": True},
            },
            "distributor": {},
        }
        result = module.extract_fields("合同编号：A-1", "a.pdf", config)
        self.assertEqual(["违约金"], result["review"]["missing_fields"])

    def test_merge_keeps_value_found_only_in_first_pass(self):
        config = {"version": 1, "contract": {"number": {"display_name": "编号", "aliases": ["编号"], "required": True}}, "distributor": {}}
        first = {"contract": {"number": {"value": "A", "evidence": []}}, "distributors": [], "boq": [], "quality_flags": [], "review": {}}
        retry = {"contract": {"number": {"value": None, "evidence": []}}, "distributors": [], "boq": [], "quality_flags": [], "review": {"missing_fields": ["编号"]}}
        merged = module.merge_missing(first, retry, config)
        self.assertEqual([], merged["review"]["missing_fields"])

    def test_extracts_heading_delivery_and_html_boq(self):
        text = "# 服务器采购合同\n货物的交付地点为甲方指定地点：北京市海淀区1号，联系人：张三。\n服务适用【6%】的增值税税率。\n<table><tr><td>内容</td><td>配置描述</td><td>数量</td><td>单价(元)</td></tr><tr><td>服务器</td><td>鲲鹏</td><td>2台</td><td>6000</td></tr></table>"
        result = module.extract_fields(text, "a.pdf")
        self.assertEqual("服务器采购合同", result["contract"]["contract_name"]["value"])
        self.assertEqual("张三", result["contract"]["receiver"]["value"])
        self.assertEqual("6%", result["contract"]["tax_rate"]["value"])
        self.assertEqual("服务器", result["boq"][0]["product_name"])

    def test_party_bank_account_does_not_leak_to_previous_party(self):
        text = "甲方：中国甲公司\n联系人：甲方联系人\n乙方：乙公司\n银行账号：6222021234567890123"
        result = module.extract_fields(text, "a.pdf")
        self.assertIsNone(result["distributors"][0]["bank_account"]["value"])
        self.assertEqual("6222021234567890123", result["distributors"][1]["bank_account"]["value"])

    def test_extracts_configured_distributor_field(self):
        config = {
            "version": 1,
            "contract": {},
            "distributor": {"dealer_level": {"display_name": "经销商等级", "aliases": ["经销商等级", "授权级别"], "required": False}},
        }
        result = module.extract_fields("经销商：甲公司\n经销商等级：金牌", "a.pdf", config)
        self.assertEqual("金牌", result["distributors"][0]["dealer_level"]["value"])

    def test_rejects_non_amount_total_and_uses_boq_tax_rate(self):
        text = "合同含税总金额：所得税金额作为损失补偿。\n<table><tr><td>产品名称</td><td>数量</td><td>单价</td><td>税率</td></tr><tr><td>A</td><td>1</td><td>100</td><td>13%</td></tr></table>"
        result = module.extract_fields(text, "a.pdf")
        self.assertIsNone(result["contract"]["tax_inclusive_total"]["value"])
        self.assertEqual("13%", result["contract"]["tax_rate"]["value"])
        self.assertNotIn("税率", result["review"]["missing_fields"])

    def test_extracts_shipping_based_account_period(self):
        result = module.extract_fields("在发货日起30日内，买方向卖方支付全部货款。", "a.pdf")
        self.assertEqual("30日内", result["contract"]["account_period"]["value"])

    def test_rejects_shifted_text_as_boq_unit_price(self):
        text = (
            "<table><tr><td>内容</td><td>数量</td><td>单价</td></tr>"
            "<tr><td>服务器</td><td>2</td><td>物理机资源采购需求</td></tr></table>"
        )
        result = module.extract_fields(text, "a.pdf")
        self.assertIsNone(result["boq"][0]["unit_price"])
        self.assertEqual(1, result["review"]["boq_missing_unit_price_count"])

    def test_rejects_template_delivery_placeholders(self):
        text = "交货地点：/省/市/区/路/号/，\n收货人：/，联系电话：/，身份证号：/。"
        result = module.extract_fields(text, "a.pdf")
        self.assertIsNone(result["contract"]["delivery_address"]["value"])
        self.assertIsNone(result["contract"]["receiver"]["value"])

    def test_order_merges_party_fields_without_borrowing_contract_fields(self):
        first = {"source_file": "a.pdf", "contract": {"contract_number": {"value": "A"}}, "review": {"missing_fields": []}, "distributors": [{"role": "卖方", "name": "甲公司", "bank_account": {"value": None}}]}
        second = {"source_file": "b.pdf", "contract": {"contract_number": {"value": "B"}}, "review": {"missing_fields": ["金额"]}, "distributors": [{"role": "供方", "name": "甲公司", "bank_account": {"value": "123"}}]}
        order = module.build_order_result([first, second], "order.zip")
        self.assertEqual("123", order["distributors"][0]["fields"]["bank_account"]["value"])
        self.assertEqual("B", order["contracts"][1]["contract"]["contract_number"]["value"])
