import json
import tempfile
import unittest
from pathlib import Path

from errors import InvalidReceiptDataError
from tools.receipt_data import ReceiptData, load_receipt_data


class TestReceiptData(unittest.TestCase):
    def setUp(self):
        self.path = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "ReceiptData.json"
        )

    def test_loads_and_exports_receipt_json(self):
        receipt_data = load_receipt_data(self.path)

        with open(self.path, encoding="utf-8") as file:
            expected = json.load(file)

        self.assertIsInstance(receipt_data, ReceiptData)
        self.assertEqual(receipt_data.to_dict(), expected)

    def test_rejects_missing_top_level_field(self):
        data = {
            "receiptid": "123",
            "header": {
                "title": "Shop",
                "subtitle": "",
                "pan": "",
                "date": "",
                "miti": "",
            },
            "body": {"row1col1": "Item", "row1col2": "Rs. 1"},
            "footer": {
                "row1col1": "Total",
                "row1col2": "Rs. 1",
                "row2": "",
                "row3": "",
            },
        }

        with self.assertRaisesRegex(InvalidReceiptDataError, "missing.*qr"):
            ReceiptData.from_dict(data)

    def test_rejects_incomplete_body_row(self):
        data = {
            "receiptid": "123",
            "header": {
                "title": "Shop",
                "subtitle": "",
                "pan": "",
                "date": "",
                "miti": "",
            },
            "body": {"row1col1": "Item"},
            "footer": {
                "row1col1": "Total",
                "row1col2": "Rs. 1",
                "row2": "",
                "row3": "",
            },
            "qr": "https://example.com",
        }

        with self.assertRaisesRegex(InvalidReceiptDataError, "row1col2"):
            ReceiptData.from_dict(data)

    def test_rejects_malformed_json_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "receipt.json"
            path.write_text("{", encoding="utf-8")

            with self.assertRaisesRegex(InvalidReceiptDataError, "not valid JSON"):
                load_receipt_data(path)


if __name__ == "__main__":
    unittest.main()
