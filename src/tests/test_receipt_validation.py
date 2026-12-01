"""
test_receipt_validation.py - verify the boundary between data and engine.

WHAT IS THIS FILE FOR?
    validate_receipt() is the first thing the pipeline does. It
    inspects the ReceiptIR the application gave us and raises
    InvalidReceiptError if the data is not well-formed: wrong types,
    out-of-range values, unknown enum values, control characters, etc.

    This file is the specification of "well-formed". Every rule the
    validator enforces should have a test here, both positive (valid
    receipts are accepted) and negative (invalid receipts are
    rejected with the right error).

WHAT IS BEING VERIFIED?
    * Valid receipts of every node type are accepted, including edge
      cases like empty receipts and floats for width_percent.
    * Invalid data is rejected with InvalidReceiptError, not a raw
      TypeError or a silently-misbehaving receipt.
    * Control characters in text are rejected. This is a SECURITY
      property (see NOTE ON CONTROL CHARACTERS below).
    * The error message names the position of the failure
      ("nodes[1]") and the node type, so a caller can locate the bug
      without stepping through the validator.

NOTE ON CONTROL CHARACTERS
    Thermal printers are controlled by byte sequences starting with
    control characters. "ESC p" (0x1B 0x70) opens the cash drawer on
    most ESC/POS printers; "GS V 0" (0x1D 0x56 0x00) cuts the paper.

    Receipts often contain text from untrusted sources: product names
    from a CSV, customer notes, addresses entered by a user. If that
    text reached the printer verbatim, a product name containing the
    bytes for "ESC p" would open the cash drawer at print time. That
    is a printer-command injection bug.

    validate_receipt is the boundary where those bytes are rejected.
    The TestControlCharacters class below is the pin: every control
    character except "\n" (which the layout engine turns into a line
    break) must raise. If a future refactor relaxes this rule, these
    tests will fail, and the reviewer must consciously decide whether
    to weaken a security property.

WHY INDIVIDUAL TESTS FOR SOME CASES AND LOOPS FOR OTHERS
    Most test methods here are one-per-rule. But a few use loops:
      * test_text_value_must_be_a_string checks 123 and None in one
        test, because both are "not a string" and the same code path.
      * test_tab_and_carriage_return_are_rejected uses subTest over
        four specific bytes, because they exercise the same
        _check_printable_text branch.

    The rule: separate tests when the failure would mean a different
    bug; loop when the same bug would produce all failures. A failure
    in "value=123" and a failure in "value=None" both mean
    "_check_printable_text accepts non-strings" — same bug, same fix.
    A failure in "escape character rejected" and a failure in "tab
    rejected" could mean different things (the first is a security
    boundary, the second might be an intentional exception) — hence
    separate tests where the intent differs.
"""

import unittest

from errors import (
    ReceiptEngineError,
    InvalidReceiptError,
    InvalidProfileError,
    LayoutError,
    CapabilityError,
    BackendError,
    TransportError,
)
from compiler.escpos_backend import ESCPosError
from ir.receipt import (
    ReceiptIR,
    TextNode,
    TextStyle,
    ColumnsNode,
    ReceiptColumn,
    SeparatorNode,
    QRNode,
    FeedNode,
    CutNode,
)
from ir.validation import validate_receipt


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def receipt_with(node):
    """
    Build a receipt with a single node.

    Most tests here check one node's validation rules in isolation.
    `receipt_with(node)` builds the minimal ReceiptIR wrapper so each
    test can focus on the node itself.
    """
    return ReceiptIR(nodes=[node])


# --------------------------------------------------
# TESTS: VALID RECEIPTS ARE ACCEPTED
# --------------------------------------------------

class TestValidReceipts(unittest.TestCase):
    """
    The positive side: valid receipts pass without raising.

    These tests are less about "the validator works" and more about
    pinning the shape of valid input. If a future change makes some
    valid receipt fail, the tests here catch it as a regression
    before the change ships and users report "I used to be able to do
    X and now I can't".
    """

    def test_complete_receipt_is_accepted(self):
        # Every node type in one receipt, with typical values. If any
        # node type's validator is too strict, this test fails.
        receipt = ReceiptIR(nodes=[
            TextNode(value="JALDIMAI FOODS",
                     style=TextStyle(alignment="center", bold=True,
                                     size="large")),
            SeparatorNode(pattern="dashed"),
            ColumnsNode(columns=[
                ReceiptColumn("Momo", 70),
                ReceiptColumn("Rs. 250", 30, "right"),
            ]),
            QRNode(value="https://example.com", size=6),
            FeedNode(lines=3),
            CutNode(mode="partial"),
        ])

        validate_receipt(receipt)  # must not raise

    def test_empty_receipt_is_accepted(self):
        # A ReceiptIR with no nodes is valid. The pipeline will send
        # only the printer initialization command, which is a valid
        # (if useless) receipt. This test exists so nobody "fixes"
        # the validator to reject empty receipts without thinking
        # about whether that is desirable.
        validate_receipt(ReceiptIR())

    def test_newline_is_allowed_in_text(self):
        # "\n" is the one control character explicitly allowed, because
        # the layout engine turns it into a new line. If this test ever
        # fails, newlines in text will break, and receipts that rely
        # on multi-line text will produce a single long line.
        validate_receipt(receipt_with(TextNode(value="line1\nline2")))

    def test_float_percent_is_accepted(self):
        # width_percent is a float, not an int. Allowing floats lets a
        # caller write 33.3/66.7 (or 1/3, 2/3) without having to
        # round. The layout engine normalizes and rounds internally.
        validate_receipt(receipt_with(ColumnsNode(columns=[
            ReceiptColumn("a", 33.3),
            ReceiptColumn("b", 66.7),
        ])))


# --------------------------------------------------
# TESTS: INVALID RECEIPTS ARE REJECTED
# --------------------------------------------------

class TestInvalidReceipts(unittest.TestCase):
    """
    The negative side: invalid data raises InvalidReceiptError.

    Every test in this class is a specific case of "the validator must
    catch this". The exceptions are chosen to match the documented
    contract: `InvalidReceiptError` (not `TypeError`, `ValueError`,
    or a silently-passing validation).
    """

    def assert_invalid(self, receipt):
        # A thin wrapper so each test reads naturally. It also ensures
        # that every negative case checks for InvalidReceiptError
        # specifically, not just "some exception".
        with self.assertRaises(InvalidReceiptError):
            validate_receipt(receipt)

    def test_not_a_receipt(self):
        # The most basic shape check. A string or None is not a
        # ReceiptIR, so the validator must reject it before trying to
        # access .nodes.
        self.assert_invalid("hello")
        self.assert_invalid(None)

    def test_nodes_not_a_list(self):
        # ReceiptIR.nodes must be a list. A string would pass the
        # isinstance(receipt, ReceiptIR) check but fail here.
        self.assert_invalid(ReceiptIR(nodes="oops"))

    def test_unknown_node_type(self):
        # A string in the nodes list is not a known node. The
        # validator catches it via the isinstance dispatcher's final
        # else branch.
        self.assert_invalid(ReceiptIR(nodes=["not a node"]))

    def test_text_value_must_be_a_string(self):
        # Two cases, one code path: non-string value.
        self.assert_invalid(receipt_with(TextNode(value=123)))
        self.assert_invalid(receipt_with(TextNode(value=None)))

    def test_bad_alignment(self):
        # "middle" is not one of the three valid alignment strings.
        # The validator uses a fixed allowlist (ALIGNMENTS).
        self.assert_invalid(receipt_with(
            TextNode(value="x", style=TextStyle(alignment="middle"))))

    def test_bad_size(self):
        # Same as alignment: a closed set of valid values.
        self.assert_invalid(receipt_with(
            TextNode(value="x", style=TextStyle(size="huge"))))

    def test_bold_must_be_bool(self):
        # "yes" is not True. The validator excludes truthy strings to
        # prevent `bool("yes") == True` from silently accepting them.
        # A caller who wants bold must use True.
        self.assert_invalid(receipt_with(
            TextNode(value="x", style=TextStyle(bold="yes"))))

    def test_style_must_be_a_textstyle(self):
        # A string cannot be a TextStyle. This catches the common bug
        # of passing `style="bold"` instead of
        # `style=TextStyle(bold=True)`.
        self.assert_invalid(receipt_with(
            TextNode(value="x", style="bold")))

    def test_column_problems(self):
        # Columns have many failure modes; each line is a distinct
        # case that exercises a specific branch of _validate_node:
        #   - empty column list
        #   - a non-Column item in the list
        #   - width_percent = 0
        #   - width_percent < 0
        #   - width_percent = NaN
        #   - width_percent is a string ("50")
        #   - column.value is not a string (5)
        #   - column.alignment is not a known value
        # All must raise InvalidReceiptError, not TypeError or
        # ValueError, because this is validation of user data, not a
        # programming error.
        self.assert_invalid(receipt_with(ColumnsNode(columns=[])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=["a"])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=[
            ReceiptColumn("a", 0)])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=[
            ReceiptColumn("a", -5)])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=[
            ReceiptColumn("a", float("nan"))])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=[
            ReceiptColumn("a", "50")])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=[
            ReceiptColumn(5, 50)])))
        self.assert_invalid(receipt_with(ColumnsNode(columns=[
            ReceiptColumn("a", 50, "middle")])))

    def test_bad_separator_pattern(self):
        # The only three valid patterns are "solid", "dashed", "dotted".
        self.assert_invalid(receipt_with(SeparatorNode(pattern="wavy")))

    def test_qr_problems(self):
        # QR validation catches:
        #   - empty value
        #   - size below minimum (only 0 and negative; the test uses 17
        #     and 256 to exercise the upper bound, which the backend
        #     would also reject but the validator catches earlier)
        #   - non-string value
        # Note that the validator now enforces 1 <= size <= 16, so
        # 17 and 256 are the specific cases that exercise "too large".
        self.assert_invalid(receipt_with(QRNode(value="", size=6)))
        self.assert_invalid(receipt_with(QRNode(value="x", size=17)))
        self.assert_invalid(receipt_with(QRNode(value="x", size=256)))
        self.assert_invalid(receipt_with(QRNode(value=42, size=6)))

    def test_feed_problems(self):
        # Feed lines must be a non-negative integer <= 255. Each line
        # exercises a different branch:
        #   - negative (below 0)
        #   - too large (above 255, the protocol limit)
        #   - non-integer (True is a bool, which is excluded)
        self.assert_invalid(receipt_with(FeedNode(lines=-1)))
        self.assert_invalid(receipt_with(FeedNode(lines=256)))
        self.assert_invalid(receipt_with(FeedNode(lines=True)))

    def test_bad_cut_mode(self):
        # Only "full" and "partial" are valid.
        self.assert_invalid(receipt_with(CutNode(mode="half")))

    def test_error_message_names_the_bad_node(self):
        # The error message must identify WHICH node failed, not just
        # that "something" failed. Without "nodes[1]" and "TextNode",
        # a caller with a 20-node receipt would have no idea which
        # one to fix.
        #
        # This test uses a valid first node and an invalid second
        # node so the message must contain "nodes[1]".
        receipt = ReceiptIR(nodes=[
            TextNode(value="fine"),
            TextNode(value=123),
        ])

        with self.assertRaises(InvalidReceiptError) as context:
            validate_receipt(receipt)

        message = str(context.exception)
        self.assertIn("nodes[1]", message)
        self.assertIn("TextNode", message)


# --------------------------------------------------
# TESTS: CONTROL CHARACTERS (SECURITY BOUNDARY)
# --------------------------------------------------

class TestControlCharacters(unittest.TestCase):
    """
    Customer-supplied text must not be able to send printer commands.

    Every case here would, if the validator missed it, send a printer
    command. "ESC p" opens the cash drawer; "ESC @" resets the
    printer; "GS V" cuts the paper. A receipt with a customer's name
    as "Bob ESC p NUL" would open the drawer at print time.

    This class is the security boundary. If any of these tests are
    removed or weakened, a malicious or accidental control character
    in user data could reach the printer.
    """

    def test_escape_character_is_rejected_in_text(self):
        # ESC p is the "open cash drawer" command.
        # This is the canonical example: a customer name containing
        # the byte sequence for "open the drawer" must not print.
        with self.assertRaises(InvalidReceiptError):
            validate_receipt(receipt_with(TextNode(value="Bob\x1bp\x00")))

    def test_gs_character_is_rejected(self):
        # GS V is the "cut the paper" command.
        # A product name containing GS V would cut the receipt.
        with self.assertRaises(InvalidReceiptError):
            validate_receipt(receipt_with(TextNode(value="\x1dV\x00")))

    def test_tab_and_carriage_return_are_rejected(self):
        # Four distinct control characters, all rejected:
        #   \t (tab)   -> printer tab alignment, unpredictable on
        #                 fixed-width thermal printers
        #   \r (CR)    -> carriage return, can overwrite the current
        #                 line on some printers
        #   \x00 (NUL) -> some printers treat as a command byte
        #   \x7f (DEL) -> not a valid character on any code page
        # The loop uses subTest so a failure names which character
        # was accepted (not just "one of these four").
        for bad in ("a\tb", "a\rb", "a\x00b", "a\x7fb"):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidReceiptError):
                    validate_receipt(receipt_with(TextNode(value=bad)))

    def test_control_character_rejected_in_column_text(self):
        # The control-character check must apply to column text, not
        # just TextNode.value. This is not a redundant test: the
        # validator's _check_printable_text function is called for
        # both, but a bug where it is called on only one path is
        # plausible. Also tests "bad\x1b@" (ESC @ = reset printer),
        # a different command from ESC p.
        with self.assertRaises(InvalidReceiptError):
            validate_receipt(receipt_with(ColumnsNode(columns=[
                ReceiptColumn("ok", 50),
                ReceiptColumn("bad\x1b@", 50),
            ])))


# --------------------------------------------------
# TESTS: ERROR HIERARCHY
# --------------------------------------------------

class TestErrorFamily(unittest.TestCase):
    """
    All engine errors share one base class.

    This is a documentation test: it pins the promise that
    `except ReceiptEngineError:` catches every engine error. A future
    change that moves one error outside the hierarchy would break
    callers who rely on that catch.

    Note that ESCPosError is included in this test even though it
    lives in escpos_backend.py, not errors.py. The hierarchy is a
    property of the whole engine, not of one file.
    """

    def test_every_engine_error_shares_one_base(self):
        # Every error class the engine can raise should be a subclass
        # of ReceiptEngineError. A new error type added to a backend
        # or stage that forgets to inherit from ReceiptEngineError
        # would be missing from this test, silently breaking the
        # "catch one base class" contract. Adding the new class here
        # forces the author to make the inheritance explicit.
        for error_class in (
            InvalidReceiptError,
            InvalidProfileError,
            LayoutError,
            CapabilityError,
            BackendError,
            TransportError,
            ESCPosError,
        ):
            with self.subTest(error=error_class.__name__):
                self.assertTrue(
                    issubclass(error_class, ReceiptEngineError)
                )

    def test_escpos_error_is_a_backend_error(self):
        # ESCPosError is a specialization of BackendError, meaning a
        # caller who catches BackendError also catches ESCPosError.
        # This is the "catch coarse or fine" pattern: BackendError
        # catches everything from the backend, ESCPosError catches
        # only the ESC/POS-specific ones.
        self.assertTrue(issubclass(ESCPosError, BackendError))


if __name__ == "__main__":
    unittest.main()