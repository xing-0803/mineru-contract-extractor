import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "manage_fields.py"
SPEC = importlib.util.spec_from_file_location("manage_fields", SCRIPT)
module = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(module)


class ManageFieldsTests(unittest.TestCase):
    def test_add_field_merges_aliases(self):
        config = {"version": 1, "contract": {}, "distributor": {}}
        updated = module.add_field(config, "违约金", ["违约金", "违约责任金额"], "contract", True)
        self.assertEqual(["违约金", "违约责任金额"], updated["contract"]["违约金"]["aliases"])
        self.assertTrue(updated["contract"]["违约金"]["required"])

    def test_add_field_rejects_unknown_scope(self):
        with self.assertRaises(ValueError):
            module.add_field({"contract": {}, "distributor": {}}, "x", ["x"], "boq", True)

