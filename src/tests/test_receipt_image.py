import tempfile
import unittest
from pathlib import Path

from PIL import Image

from compiler.render_plan import (
    ColumnsOperation,
    CutOperation,
    FeedOperation,
    QROperation,
    RenderColumn,
    RenderLine,
    RenderPlan,
    SeparatorOperation,
    TextOperation,
    RenderStyle,
)
from printer.printer_profile import load_printer_profile
from tools.receipt_image import render_receipt_png


class ReceiptImageTests(unittest.TestCase):
    def test_render_uses_profile_width_and_saves_png(self):
        profile_path = (
            Path(__file__).resolve().parents[1]
            / "printer"
            / "epson_tm_t20iv.json"
        )
        profile = load_printer_profile(profile_path)
        plan = RenderPlan(
            printer_id="test",
            operations=[
                TextOperation(
                    "RECEIPT",
                    RenderStyle(alignment="center", bold=True, size="double"),
                ),
                ColumnsOperation(
                    lines=[
                        RenderLine(
                            columns=[
                                RenderColumn("Item", 30),
                                RenderColumn("1.00", 12, "right"),
                            ]
                        )
                    ]
                ),
                SeparatorOperation(character="-", repeat=42),
                QROperation(data="https://example.com", size=4),
                FeedOperation(lines=2),
                CutOperation(),
            ],
        )

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_path = Path(temporary_directory) / "preview.png"
            result = render_receipt_png(plan, profile, output_path)

            self.assertEqual(result, output_path)
            with Image.open(result) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(
                    image.size[0],
                    profile.media.printable_width_dots,
                )
                self.assertGreater(image.size[1], 0)
                self.assertEqual(image.getextrema()[0], 0)


if __name__ == "__main__":
    unittest.main()
