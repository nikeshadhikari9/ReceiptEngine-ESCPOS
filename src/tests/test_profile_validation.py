"""
test_layout_columns.py - verify column width allocation and wrapping.

WHAT IS THIS FILE FOR?
    The layout engine converts column percentages (the user's "70%")
    into exact character counts (the backend's "34 characters"). The
    conversion uses the "largest remainder" method, which is fair but
    non-obvious: a naive 70% of 48 columns is 33.6, and rounding it
    to 34 vs. 33 depends on the OTHER columns' fractions, not just
    this one's.

    This file verifies:
      * The exact character counts the algorithm produces for common
        splits on both 80 mm (48 columns) and 58 mm (32 columns)
        printers.
      * The invariant that widths always sum to the line width.
      * That percentages not adding to 100 are scaled correctly.
      * That column content that doesn't fit wraps onto extra lines,
        with empty cells for columns that have run out of text.
      * That invalid inputs are rejected at the right stage with the
        right error type.
      * That the widths produced by layout match the widths the
        backend actually pads to (the pipeline round-trip test).

WHY THE EXACT WIDTHS MATTER
    A test like `test_70_30_split` asserts [34, 14], not "sums to 48
    and first is bigger". The difference matters: [33, 15] also sums to
    48 and also has a bigger first column, but it's wrong for this
    split because 70% of 48 is 33.6 (rounds to 34, not 33) and 30% is
    14.4 (rounds to 14, not 15). If the algorithm ever changed to
    "round each column independently", [33, 15] would become possible
    for some inputs, and this test is what would catch it.

WHY INDIVIDUAL TESTS INSTEAD OF A LOOP
    Some files (test_profile_validation.py) use a loop with
    `subTest` for many similar error cases. This file does not,
    for two reasons:
      1. Each split here has a different expected output, so the
         loop body would need per-case data anyway. A loop over a
         table of (input, expected) pairs is fine for errors (where
         the assertion is always "raises"), but for successful cases
         the explicit test names document the case better.
      2. The exact character counts are the interesting part of each
         test. Naming them in the method name ("70_30 on 80mm",
         "70_30 on 58mm") makes failures immediately interpretable.
"""

import unittest

from ir.receipt import ReceiptIR, ReceiptColumn, ColumnsNode
from printer.printer_profile import (
    PrinterProfile,
    PrinterIdentification,
    PrinterMedia,
    PrinterCapabilities,
    PrinterEncoding,
    PrinterLayout,
)
from compiler.layout_engine import LayoutEngine, LayoutError
from errors import InvalidReceiptError
from compiler.capability_resolver import CapabilityResolver
from compiler.escpos_backend import ESCPosBackend


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def make_profile(character_columns=48, printable_dots=576):
    """
    Build a printer profile. Defaults describe an 80 mm printer.

    The two knobs are the only ones that affect column allocation:
    `character_columns` is the line width in characters, and
    `printable_dots` is used to convert margins to character columns
    (with zero margins here, so it has no effect on these tests).
    """
    return PrinterProfile(
        printer_id="printer_001",
        identification=PrinterIdentification(
            manufacturer="EPSON", model="TM-T20IV"
        ),
        media=PrinterMedia(
            paper_width_mm=80,
            printable_width_dots=printable_dots,
            character_columns=character_columns,
        ),
        capabilities=PrinterCapabilities(
            qr_code=True, barcode=True, raster=True, cutting=True
        ),
        encoding=PrinterEncoding(),
        supported_transports=["network"],
        layout=PrinterLayout(left_margin_dots=0, right_margin_dots=0),
    )


def make_receipt(*columns):
    """
    Build a receipt containing one row of columns.

    This helper exists because every test in this file needs exactly
    this shape: a ReceiptIR wrapping a single ColumnsNode. The
    ReceiptIR wrapper is what ReceiptPrinter and LayoutEngine expect;
    the ColumnsNode is where the interesting content lives.
    """
    return ReceiptIR(nodes=[ColumnsNode(columns=list(columns))])


def widths_of_first_line(plan):
    """
    Return the character width of each column on the first printed line.

    The layout engine produces a RenderPlan whose first operation is a
    ColumnsOperation. That operation's `.lines` list contains one
    RenderLine per physical row; for a single-row table, `.lines[0]`
    is that row. Extracting the widths from it is what the width tests
    need to assert on.
    """
    first_line = plan.operations[0].lines[0]
    return [column.width for column in first_line.columns]


# --------------------------------------------------
# TESTS: EXACT WIDTHS
# --------------------------------------------------

class TestColumnWidths(unittest.TestCase):
    """
    Verify the exact integer widths produced by the largest-remainder
    algorithm on the common splits and both common paper sizes.

    These tests are the specification of the algorithm's behavior. If
    a future change to `_calculate_column_widths` produces different
    outputs, these tests fail and force the author to decide whether
    the new behavior is actually better.
    """

    def setUp(self):
        self.engine = LayoutEngine()

    def test_70_30_split_on_80mm_printer(self):
        # 70% of 48 = 33.6, 30% of 48 = 14.4. Flooring both gives
        # [33, 14] = 47, with a remainder of 1. The 1 goes to the
        # column with the larger fractional part: 0.6 > 0.4, so
        # column 0 gets +1, giving [34, 14].
        receipt = make_receipt(
            ReceiptColumn("Chicken Momo", width_percent=70),
            ReceiptColumn("Rs. 350", width_percent=30, alignment="right"),
        )
        plan = self.engine.layout(receipt, make_profile(48, 576))

        # 48 * 0.70 = 33.6 and 48 * 0.30 = 14.4. The leftover character
        # goes to the column with the larger fraction, so 34 + 14.
        self.assertEqual(widths_of_first_line(plan), [34, 14])

    def test_same_receipt_on_58mm_printer_gives_different_layout(self):
        # Same receipt, narrower paper. 70% of 32 = 22.4, 30% of 32 =
        # 9.6. Flooring gives [22, 9] = 31, remainder 1. The larger
        # fraction is 0.6 vs 0.4 in favour of column 0, so column 0
        # gets +1: [22, 10]. Wait — that means the price column gets
        # 10, not 9. The math works because rounding brings it up to
        # 10. Checking this by hand is easy to get wrong; the test
        # is the authoritative statement.
        receipt = make_receipt(
            ReceiptColumn("Chicken Momo", width_percent=70),
            ReceiptColumn("Rs. 350", width_percent=30, alignment="right"),
        )
        plan = self.engine.layout(receipt, make_profile(32, 384))

        self.assertEqual(widths_of_first_line(plan), [22, 10])

    def test_widths_always_add_up_to_the_line_width(self):
        # The most important invariant: whatever the input percentages,
        # the sum of widths equals the total line width exactly. If
        # this ever fails, the row will be either too short (blank
        # columns at the right) or too long (overflow, possibly
        # rejected by the backend).
        #
        # The four splits cover: a common two-column case, an even
        # split, three-way with a clear majority, and four-way with
        # a 10/20/30/40 distribution. Together they exercise different
        # tie-break scenarios and different numbers of remainder
        # characters.
        splits = [(70, 30), (50, 50), (33, 33, 34), (10, 20, 30, 40)]

        for percents in splits:
            with self.subTest(percents=percents):
                columns = [
                    ReceiptColumn("x", width_percent=p) for p in percents
                ]
                plan = self.engine.layout(
                    make_receipt(*columns), make_profile(48, 576)
                )
                self.assertEqual(sum(widths_of_first_line(plan)), 48)

    def test_percentages_not_adding_to_100_are_scaled(self):
        # The percentages are a RATIO, not an absolute quantity. [1, 1]
        # is the same as [50, 50] or [100, 100]. This matters because
        # it lets a user write "weights" (e.g. item name is 3x the
        # price column) without knowing the total.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=1),
            ReceiptColumn("b", width_percent=1),
        )
        plan = self.engine.layout(receipt, make_profile(48, 576))

        self.assertEqual(widths_of_first_line(plan), [24, 24])

    def test_widths_are_whole_numbers(self):
        # Character counts must be integers. The backend's
        # .ljust()/.rjust() take int arguments, and a float would
        # either TypeError or be silently truncated by Python. This
        # test pins the "always int" contract of the layout engine.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=70),
            ReceiptColumn("b", width_percent=30),
        )
        plan = self.engine.layout(receipt, make_profile())

        for width in widths_of_first_line(plan):
            self.assertIsInstance(width, int)


# --------------------------------------------------
# TESTS: WRAPPING
# --------------------------------------------------

class TestColumnWrapping(unittest.TestCase):
    """
    Verify that long cell content wraps onto additional lines, and
    that shorter cells in the same row stay empty on those extra lines.

    Wrapping in column context has an extra requirement beyond
    text wrapping: the resulting RenderLines must stay rectangular,
    so a cell that has run out of text still has to be represented
    by an empty RenderColumn of the correct width. Otherwise the
    backend's padding would misalign the row.
    """

    def test_long_text_wraps_onto_extra_lines(self):
        # The first column gets 20% of 48 = ~9 characters. "Chicken
        # Momo Special Combo" is 24 characters, so it wraps to at
        # least 3 lines. The second column ("Rs. 350") fits on one
        # line, so its cell is empty on lines 2 and 3. The assertions
        # check both the wrap and the empty-padding behavior.
        receipt = make_receipt(
            ReceiptColumn("Chicken Momo Special Combo", width_percent=20),
            ReceiptColumn("Rs. 350", width_percent=80, alignment="right"),
        )
        plan = LayoutEngine().layout(receipt, make_profile(48, 576))
        lines = plan.operations[0].lines

        # The narrow first column cannot fit the name on one line.
        self.assertGreater(len(lines), 1)

        # The price is short, so on the extra lines its cell is empty.
        self.assertEqual(lines[0].columns[1].text, "Rs. 350")
        self.assertEqual(lines[1].columns[1].text, "")

    def test_no_text_is_wider_than_its_column(self):
        # The invariant: every column's text length is <= its width.
        # This is the property the backend relies on (it rejects
        # overflowing cells). A regression here would either produce
        # visually broken rows (if the backend truncated) or a crash
        # (if it raised). Testing both cells of both lines catches
        # both the "word fits" and "word wraps" branches of the
        # wrapping algorithm.
        receipt = make_receipt(
            ReceiptColumn("Extraordinarily-long-word-here", width_percent=20),
            ReceiptColumn("ok", width_percent=80),
        )
        plan = LayoutEngine().layout(receipt, make_profile(48, 576))

        for line in plan.operations[0].lines:
            for column in line.columns:
                self.assertLessEqual(len(column.text), column.width)


# --------------------------------------------------
# TESTS: ERROR PATHS
# --------------------------------------------------

class TestColumnErrors(unittest.TestCase):
    """
    Verify the two failure modes for columns:

      * Invalid data (zero or negative width, no columns at all) is
        rejected by validate_receipt -> InvalidReceiptError.
      * Data that is valid but cannot fit the printer (too many
        columns for a tiny line) is rejected by the layout engine
        -> LayoutError.

    The difference is which stage catches the error, and that
    difference is what this class pins.
    """

    def test_no_columns_is_rejected(self):
        # An empty ColumnsNode is invalid data; validate_receipt
        # catches it before the layout engine ever tries to compute
        # widths (which would need max() on an empty sequence and
        # crash).
        with self.assertRaises(InvalidReceiptError):
            LayoutEngine().layout(make_receipt(), make_profile())

    def test_zero_percent_is_rejected(self):
        # width_percent=0 is invalid data. The IR validator rejects it
        # because 0 would produce a column with 0 or negative width
        # after rounding.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=0),
            ReceiptColumn("b", width_percent=100),
        )
        with self.assertRaises(InvalidReceiptError):
            LayoutEngine().layout(receipt, make_profile())

    def test_negative_percent_is_rejected(self):
        # Same as zero, but even more clearly a bug in the caller.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=-10),
            ReceiptColumn("b", width_percent=110),
        )
        with self.assertRaises(InvalidReceiptError):
            LayoutEngine().layout(receipt, make_profile())

    def test_too_many_columns_for_a_tiny_printer_is_rejected(self):
        # A profile with only 2 character columns is physically
        # possible (a ticket printer, perhaps) but cannot fit 3
        # columns. This is NOT invalid data (each column is a valid
        # ReceiptColumn with width_percent=1), so validate_receipt
        # accepts it. The layout engine rejects it with LayoutError
        # when it tries to allocate widths and one column would end
        # up with 0 characters.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=1),
            ReceiptColumn("b", width_percent=1),
            ReceiptColumn("c", width_percent=1),
        )
        # Only 2 character cells exist, so 3 columns cannot all fit.
        with self.assertRaises(LayoutError):
            LayoutEngine().layout(receipt, make_profile(2, 16))


# --------------------------------------------------
# TESTS: THROUGH THE FULL PIPELINE
# --------------------------------------------------

class TestColumnsThroughWholePipeline(unittest.TestCase):
    """
    Receipt -> layout -> capability check -> ESC/POS bytes.

    The tests above exercise one stage at a time. These run the whole
    pipeline and check that the widths produced by layout actually
    match the padding applied by the backend. If the two ever disagree
    (e.g. layout computes 34 but backend pads to 33), this is where
    it would show up.
    """

    def compile(self, receipt, profile):
        """
        Run the pipeline stages without a transport.

        This is the same sequence ReceiptPrinter.print_receipt() would
        execute, minus the final send. Returning the bytes lets each
        test assert on the actual output rather than on intermediate
        state.
        """
        plan = LayoutEngine().layout(receipt, profile)
        resolved = CapabilityResolver().resolve(plan, profile)
        return ESCPosBackend().render(resolved, profile)

    def test_row_is_padded_to_exactly_the_line_width(self):
        # 70/30 on 48 columns is [34, 14] (per TestColumnWidths). The
        # backend should ljust the item name to 34 and rjust the price
        # to 14, producing a 48-character row. If layout and backend
        # disagreed by even one character, this assertion would fail.
        receipt = make_receipt(
            ReceiptColumn("Chicken Momo - Special", width_percent=70),
            ReceiptColumn("Rs. 350", width_percent=30, alignment="right"),
        )
        output = self.compile(receipt, make_profile(48, 576))

        expected_row = (
            "Chicken Momo - Special".ljust(34) + "Rs. 350".rjust(14)
        ).encode("ascii")

        self.assertEqual(len(expected_row), 48)
        self.assertIn(expected_row, output)

    def test_same_receipt_prints_narrower_on_58mm(self):
        # Same 70/30 split, different paper. The row must be padded
        # to 32 characters (22 + 10), not 48. This test exists
        # specifically to prove that the same ReceiptIR on a different
        # profile produces a proportionally different row, without
        # any change to the caller's code.
        receipt = make_receipt(
            ReceiptColumn("Coke", width_percent=70),
            ReceiptColumn("Rs. 60", width_percent=30, alignment="right"),
        )
        output = self.compile(receipt, make_profile(32, 384))

        expected_row = (
            "Coke".ljust(22) + "Rs. 60".rjust(10)
        ).encode("ascii")

        self.assertEqual(len(expected_row), 32)
        self.assertIn(expected_row, output)


if __name__ == "__main__":
    unittest.main()