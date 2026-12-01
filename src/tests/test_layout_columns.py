"""
test_layout_columns.py - verify column width allocation and wrapping.

WHAT IS THIS FILE FOR?
    Columns are the most arithmetic-heavy part of the layout engine.
    The engine has to:
      * Convert percentages into integer character counts that add up
        to exactly the line width (no gaps, no overflow).
      * Wrap each cell's text to its exact allocated width.
      * Pad the resulting rows so every cell fits.
    Every one of these has a wrong-but-plausible implementation, and a
    wrong answer produces a receipt that looks almost right.

    This file pins the exact numbers for a handful of splits, so a
    change to the allocation algorithm is caught by a failing test, not
    by a user noticing that their "70/30" receipt is now "69/31".

WHY SPECIFIC NUMBERS (34, 14, 22, 10) AND NOT JUST "SUMS TO 48"
    "Sums to 48" is a necessary property but not sufficient. A
    naive implementation (round each percentage, accept the leftover)
    would pass "sums to 48" but produce [34, 14] on one input and
    [33, 15] on another, because rounding is not additive. The
    specific numbers pin the *distribution* of the leftover characters,
    which is what makes the layout look fair rather than biased.

    The extra character goes to the column with the larger fractional
    remainder (0.6 for the 70% column, 0.4 for the 30% column), which
    is the largest-remainder method. The exact values in the tests are
    what that method produces.

WHY SOME TESTS USE 80 MM (48 cols) AND SOME USE 58 MM (32 cols)
    The same receipt must produce different-but-correct layouts on
    different papers. Testing both proves the layout is genuinely
    printer-relative: it is not a hardcoded "34 and 14", it is "70% and
    30% of whatever the printer has".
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
    """Build a printer profile. Defaults describe an 80 mm printer."""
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
    """Build a receipt containing one row of columns."""
    return ReceiptIR(nodes=[ColumnsNode(columns=list(columns))])


def widths_of_first_line(plan):
    """
    Return the character width of each column on the first printed line.

    Allocated widths are the same across every line of the same row
    (only the text differs), so reading the first line is sufficient.
    The helper hides the RenderPlan structure so tests can focus on
    the numbers they care about.
    """
    first_line = plan.operations[0].lines[0]
    return [column.width for column in first_line.columns]


# --------------------------------------------------
# TESTS: WIDTH ALLOCATION
# --------------------------------------------------

class TestColumnWidths(unittest.TestCase):
    """
    Pin the exact integers the layout engine allocates for a given
    (width_percent, total_width) combination.

    These tests are intentionally exact: 34, not "some integer >= 33".
    If the allocation algorithm changes (e.g. from largest-remainder
    to a different rounding strategy), these tests will fail and the
    author must consciously decide whether the new behavior is
    acceptable. A more lenient test ("widths sum to 48 and each is
    within 1 of the percentage") would pass on multiple algorithms
    and therefore catch nothing.
    """

    def setUp(self):
        self.engine = LayoutEngine()

    def test_70_30_split_on_80mm_printer(self):
        # 48 * 0.70 = 33.6 and 48 * 0.30 = 14.4. The largest-remainder
        # method floors both (33 and 14), leaving 1 character. That
        # character goes to the column with the larger fractional
        # remainder: column 0 has 0.6, column 1 has 0.4, so column 0
        # gets it. Result: [34, 14].
        #
        # If the algorithm changed to bias the last column (a common
        # alternative), the result would be [33, 15]. This test would
        # catch that change.
        receipt = make_receipt(
            ReceiptColumn("Chicken Momo", width_percent=70),
            ReceiptColumn("Rs. 350", width_percent=30, alignment="right"),
        )
        plan = self.engine.layout(receipt, make_profile(48, 576))

        # 48 * 0.70 = 33.6 and 48 * 0.30 = 14.4. The leftover character
        # goes to the column with the larger fraction, so 34 + 14.
        self.assertEqual(widths_of_first_line(plan), [34, 14])

    def test_same_receipt_on_58mm_printer_gives_different_layout(self):
        # 32 * 0.70 = 22.4 and 32 * 0.30 = 9.6. Floors give 22 and 9,
        # leaving 1 character. Column 1 has the larger remainder
        # (0.6 > 0.4), so it gets the extra: [22, 10].
        #
        # This test proves the layout is printer-relative, not
        # hardcoded. Same receipt, same percentages, different paper,
        # different exact widths.
        receipt = make_receipt(
            ReceiptColumn("Chicken Momo", width_percent=70),
            ReceiptColumn("Rs. 350", width_percent=30, alignment="right"),
        )
        plan = self.engine.layout(receipt, make_profile(32, 384))

        self.assertEqual(widths_of_first_line(plan), [22, 10])

    def test_widths_always_add_up_to_the_line_width(self):
        # A property test: for a variety of split configurations, the
        # allocated widths must sum to exactly the total width. This is
        # the "no gaps, no overflow" invariant. It is checked with
        # several split shapes to catch edge cases in the algorithm:
        #   (70, 30)              two columns, one leftover
        #   (50, 50)              two columns, no leftover
        #   (33, 33, 34)          three columns, one likely leftover
        #   (10, 20, 30, 40)      four columns, several leftovers
        # Different shapes catch different bugs; a single (70, 30)
        # would pass even if the algorithm broke on 3+ columns.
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
        # Percentages do not have to add up to 100. The layout engine
        # normalizes them. (1, 1) means "equal shares", not "1% each".
        # The result on 48 columns is (24, 24).
        #
        # A bug that forgot to normalize would try to allocate 1% of
        # 48 (0 characters after floor), then fail with "column width
        # must be greater than zero". This test catches that.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=1),
            ReceiptColumn("b", width_percent=1),
        )
        plan = self.engine.layout(receipt, make_profile(48, 576))

        self.assertEqual(widths_of_first_line(plan), [24, 24])

    def test_widths_are_whole_numbers(self):
        # The layout engine works in floating point internally (70% of
        # 48 is 33.6), but the *output* must be integers. A RenderColumn
        # with width=33.6 would fail in the backend (where .ljust()
        # requires an int) or produce ambiguous behavior on the printer.
        # This test asserts the floor/round step happened.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=70),
            ReceiptColumn("b", width_percent=30),
        )
        plan = self.engine.layout(receipt, make_profile())

        for width in widths_of_first_line(plan):
            self.assertIsInstance(width, int)


# --------------------------------------------------
# TESTS: TEXT WRAPPING
# --------------------------------------------------

class TestColumnWrapping(unittest.TestCase):
    """
    A cell whose text exceeds its width must wrap onto extra physical
    lines. The other cells in the row must remain empty on those extra
    lines (so the row stays rectangular).
    """

    def test_long_text_wraps_onto_extra_lines(self):
        # The narrow first column (20% of 48 = ~9 characters) cannot
        # fit "Chicken Momo Special Combo" (23 characters). The row
        # wraps onto multiple lines. The second column's content
        # appears only on the first line; the extra lines have empty
        # cells there (because the price fit on one line).
        #
        # This is what makes a table rectangular: every physical line
        # must have a cell for every column, even if the cell is empty.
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
        # A universal invariant: after layout, no cell's text may
        # exceed its allocated width. If a bug allowed overflow, the
        # backend would raise ESCPosError (see test_escpos_backend.py's
        # test_column_width_overflow). This test proves the layout
        # engine prevents that from happening in the first place.
        #
        # The chosen input uses a single very long word, which triggers
        # the word-breaking path (chunking) rather than the word-wrap
        # path. Both must respect the width limit.
        receipt = make_receipt(
            ReceiptColumn("Extraordinarily-long-word-here", width_percent=20),
            ReceiptColumn("ok", width_percent=80),
        )
        plan = LayoutEngine().layout(receipt, make_profile(48, 576))

        for line in plan.operations[0].lines:
            for column in line.columns:
                self.assertLessEqual(len(column.text), column.width)


# --------------------------------------------------
# TESTS: ERROR CASES
# --------------------------------------------------

class TestColumnErrors(unittest.TestCase):
    """
    Invalid column configurations must fail at the correct stage with
    the correct exception type.

    These tests are about *which* error is raised, not just that some
    error is raised. A malformed input that gets rejected for the wrong
    reason (e.g. the receipt rejects zero columns but the message says
    "width must be > 0") is still a bug, because it misleads the
    caller about what to fix.
    """

    def test_no_columns_is_rejected(self):
        # ColumnsNode with no columns: caught by validate_receipt
        # (InvalidReceiptError), because a row with no cells is
        # meaningless at the data level. The layout engine would
        # crash on max([]) if it got here.
        with self.assertRaises(InvalidReceiptError):
            LayoutEngine().layout(make_receipt(), make_profile())

    def test_zero_percent_is_rejected(self):
        # Zero percent for any column: caught by validate_receipt
        # (InvalidReceiptError). A zero-percent column would allocate
        # zero characters, which cannot hold any text and cannot be
        # displayed. Better to reject the input than produce a broken
        # layout.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=0),
            ReceiptColumn("b", width_percent=100),
        )
        with self.assertRaises(InvalidReceiptError):
            LayoutEngine().layout(receipt, make_profile())

    def test_negative_percent_is_rejected(self):
        # Negative percentages are meaningless, and would break the
        # normalization (sum of percentages would be < 100 or could
        # even be <= 0). Also caught by validate_receipt.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=-10),
            ReceiptColumn("b", width_percent=110),
        )
        with self.assertRaises(InvalidReceiptError):
            LayoutEngine().layout(receipt, make_profile())

    def test_too_many_columns_for_a_tiny_printer_is_rejected(self):
        # Unlike the previous three errors, this one is a *layout*
        # error, not a validation error. The data is valid (3 positive
        # percentages), but the printer is too narrow to give each
        # column at least one character. LayoutError is the right
        # exception: the receipt cannot be laid out on *this* printer
        # (it might be fine on a wider one).
        #
        # 2 columns on a 2-character printer: 3 columns at (1, 1, 1)
        # would normalize to 0.67 chars each, which floors to 0 for
        # every column. The layout engine rejects this rather than
        # producing zero-width cells.
        receipt = make_receipt(
            ReceiptColumn("a", width_percent=1),
            ReceiptColumn("b", width_percent=1),
            ReceiptColumn("c", width_percent=1),
        )
        # Only 2 character cells exist, so 3 columns cannot all fit.
        with self.assertRaises(LayoutError):
            LayoutEngine().layout(receipt, make_profile(2, 16))


# --------------------------------------------------
# TESTS: END-TO-END
# --------------------------------------------------

class TestColumnsThroughWholePipeline(unittest.TestCase):
    """
    Receipt -> layout -> capability check -> ESC/POS bytes.

    The only tests in this file that exercise the full pipeline. Their
    value is proving that the *widths* computed by the layout engine
    actually produce the expected *padded bytes* in the final output.
    A layout engine bug and a backend padding bug would both show up
    as a wrong row in the printed receipt; these tests pin the exact
    row bytes for a known input, catching either type of bug.
    """

    def compile(self, receipt, profile):
        """
        Run the three post-validation stages: layout, resolve, encode.
        Returns the final ESC/POS bytes.
        """
        plan = LayoutEngine().layout(receipt, profile)
        resolved = CapabilityResolver().resolve(plan, profile)
        return ESCPosBackend().render(resolved, profile)

    def test_row_is_padded_to_exactly_the_line_width(self):
        # "Chicken Momo - Special" is 22 chars, which fits in 34
        # columns with 12 trailing spaces. "Rs. 350" is 7 chars, which
        # fits in 14 columns with 7 leading spaces. The final row must
        # be exactly 48 characters.
        #
        # The test asserts on the literal padded row bytes. If padding
        # were off by one, or the widths were wrong, the row would not
        # match.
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
        # Same input as the 80 mm test but on 58 mm paper (32 columns).
        # The row is now 32 characters, proving the pipeline produces
        # different output for different printers from the same
        # ReceiptIR.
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