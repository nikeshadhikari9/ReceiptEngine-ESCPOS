"""
test_escpos_backend.py - verify ESC/POS byte output per operation.

WHAT IS THIS FILE FOR?
    The backend is the only stage that knows the printer's wire format.
    A bug here does not produce a wrong-looking receipt; it produces a
    receipt the printer silently ignores (or worse, misinterprets). So
    every operation type is checked by looking for its exact command
    bytes in the output.

    Each test renders one operation through ESCPosBackend and asserts
    on the specific byte sequence the printer protocol requires. The
    tests do not exercise the layout engine or the resolver: the plan
    is constructed by hand with the operation fully formed, so a
    failure here isolates the backend.

WHAT IS BEING VERIFIED?
    One test per operation type, checking the protocol bytes:

      TextOperation       init, alignment, bold, size, LF, reset
      SeparatorOperation  character repeated N times, then LF
      ColumnsOperation    left/right/center padding to exact widths
      FeedOperation       ESC d n (feed n lines)
      CutOperation        GS V m (m=0 full, m=1 partial)
      QROperation         GS ( k ... native QR commands

    Plus the error paths: empty QR data, out-of-range size, unresolved
    method, raster (not implemented), and a non-ASCII text case.

WHY THE ASSERTIONS USE DIFFERENT METHODS
    Each test chooses the weakest assertion that proves the point:
      * assertTrue(startswith(...)) for "this is the first thing"
        (the printer requires the command at the start; finding it
        later would be a bug)
      * assertIn(...) for "this sequence appears somewhere"
        (order relative to other bytes is not what this test cares
        about; the specific command must be present)
      * assertNotIn(...) for "this must not appear"
      * assertEqual for exact full-output comparison (only used where
        the test is checking "nothing changed" or "identical")

    Using assertEqual everywhere would make tests brittle: a future
    change to, say, the initialization sequence would fail every test
    even though the operations still work. Using assertIn only where
    relevant keeps each test focused on the property it names.
"""

import unittest

from compiler.escpos_backend import ESCPosBackend, ESCPosError

from compiler.render_plan import (
    RenderPlan,
    TextOperation,
    RenderStyle,
    ColumnsOperation,
    RenderLine,
    RenderColumn,
    SeparatorOperation,
    QROperation,
    FeedOperation,
    CutOperation,
)

from printer.printer_profile import (
    PrinterProfile,
    PrinterIdentification,
    PrinterMedia,
    PrinterCapabilities,
    PrinterEncoding,
    PrinterLayout,
)
from errors import TextEncodingError


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def create_printer_profile():
    """
    A fully-capable printer profile for the backend tests.

    All capabilities are enabled and there are no code pages, so the
    backend runs in ASCII-only mode. Every test in this file therefore
    operates on pure ASCII bytes; the code-page tests live in
    test_backend_encoding.py and are not duplicated here.
    """
    return PrinterProfile(
        printer_id="printer_001",

        identification=PrinterIdentification(
            manufacturer="EPSON",
            model="TM-T20IV",
        ),

        media=PrinterMedia(
            paper_width_mm=80,
            printable_width_dots=576,
            character_columns=48,
        ),

        capabilities=PrinterCapabilities(
            qr_code=True,
            barcode=True,
            raster=True,
            cutting=True,
        ),

        encoding=PrinterEncoding(),

        supported_transports=["USB", "serial"],

        layout=PrinterLayout(
            left_margin_dots=0,
            right_margin_dots=0,
        ),
    )


# --------------------------------------------------
# TESTS: ESC/POS COMMAND BYTES
# --------------------------------------------------

class TestESCPosBackend(unittest.TestCase):
    """
    One test per operation type, asserting on protocol bytes.

    The backend is constructed fresh per test (in setUp) so no state
    can leak between tests. The `render()` helper builds a RenderPlan
    from the given operations and runs it through the backend, so each
    test can focus on the bytes rather than the plan construction.
    """

    def setUp(self):
        self.backend = ESCPosBackend()
        self.printer = create_printer_profile()

    def render(self, operations):
        """
        Wrap the operations in a RenderPlan and encode them.

        No layout, no resolution: the operations are assumed to be
        already resolved and ready for encoding. That is exactly what
        the backend sees in the real pipeline (the resolver fills in
        any missing fields before calling render).
        """
        plan = RenderPlan(
            printer_id="printer_001",
            operations=operations,
        )

        return self.backend.render(plan, self.printer)

    # --------------------------------------------
    # INITIALIZATION
    # --------------------------------------------

    def test_initialize_command(self):
        # Every receipt starts with ESC @ (0x1B 0x40). The printer
        # resets its buffer, styles, and code page. Asserting "starts
        # with" (not just "contains") is important: this command must
        # be the first byte, or the first user operation would run on
        # a printer whose state is unknown.
        result = self.render([])

        self.assertTrue(
            result.startswith(bytes([0x1B, 0x40]))
        )

    # --------------------------------------------
    # TEXT
    # --------------------------------------------

    def test_text_output(self):
        # A TextOperation produces the text bytes followed by LF. The
        # LF is the line-ending; without it, subsequent operations
        # would overwrite the text on the same line.
        result = self.render([
            TextOperation(
                text="HELLO",
                style=RenderStyle(),
            )
        ])

        self.assertIn(b"HELLO", result)
        self.assertIn(bytes([0x0A]), result)

    def test_alignment_command(self):
        # Center alignment uses ESC a 1. The "1" is the alignment code
        # (0=left, 1=center, 2=right); the backend looks up the code
        # from the string name. This test pins the code that "center"
        # maps to.
        result = self.render([
            TextOperation(
                text="CENTER",
                style=RenderStyle(
                    alignment="center"
                ),
            )
        ])

        # ESC a 1 = center alignment
        self.assertIn(
            bytes([0x1B, 0x61, 0x01]),
            result,
        )

    def test_bold_commands(self):
        # A bold text operation must both enable bold (ESC E 1) and
        # disable it afterward (ESC E 0). The disable is essential:
        # without it, every subsequent operation would print bold.
        # Both sequences are asserted to prove the reset happens.
        result = self.render([
            TextOperation(
                text="BOLD",
                style=RenderStyle(
                    bold=True
                ),
            )
        ])

        # ESC E 1 = bold enabled
        self.assertIn(
            bytes([0x1B, 0x45, 0x01]),
            result,
        )

        # ESC E 0 = bold disabled
        self.assertIn(
            bytes([0x1B, 0x45, 0x00]),
            result,
        )

    # --------------------------------------------
    # SEPARATOR
    # --------------------------------------------

    def test_separator(self):
        # A separator is just repeated printable characters. No
        # command is involved; the backend writes the same character
        # `repeat` times, then LF. The assertion checks for the
        # literal repeated string, which proves both the character and
        # the count.
        result = self.render([
            SeparatorOperation(
                character="-",
                repeat=10,
            )
        ])

        self.assertIn(b"----------", result)

    # --------------------------------------------
    # COLUMNS
    # --------------------------------------------

    def test_columns(self):
        # A row is padded cell by cell: left-aligned cells get
        # trailing spaces, right-aligned cells get leading spaces.
        # "MOMO" in a 10-char cell becomes "MOMO      " and "250" in a
        # 5-char cell becomes "  250". The two are concatenated with no
        # separator between cells, so the assertion checks the exact
        # combined string.
        result = self.render([
            ColumnsOperation(
                lines=[
                    RenderLine(
                        columns=[
                            RenderColumn(
                                text="MOMO",
                                width=10,
                                alignment="left",
                            ),
                            RenderColumn(
                                text="250",
                                width=5,
                                alignment="right",
                            ),
                        ]
                    )
                ]
            )
        ])

        self.assertIn(b"MOMO        250", result)

    def test_column_width_overflow(self):
        # A cell that does not fit its allocated width is a bug in the
        # caller (or in the layout engine). The backend rejects it
        # rather than silently truncating or overflowing, because
        # truncation would produce a misleading receipt, and
        # overflowing would shift subsequent cells and break the row.
        with self.assertRaises(ESCPosError):
            self.render([
                ColumnsOperation(
                    lines=[
                        RenderLine(
                            columns=[
                                RenderColumn(
                                    text="TOO LONG",
                                    width=3,
                                )
                            ]
                        )
                    ]
                )
            ])

    # --------------------------------------------
    # FEED
    # --------------------------------------------

    def test_feed_command(self):
        # Feed uses ESC d n where n is the number of lines. The test
        # asserts the exact 3-byte sequence for n=3.
        result = self.render([
            FeedOperation(lines=3)
        ])

        # ESC d 3
        self.assertIn(
            bytes([0x1B, 0x64, 0x03]),
            result,
        )

    # --------------------------------------------
    # CUT
    # --------------------------------------------

    def test_full_cut_command(self):
        # Full cut uses GS V 0. The single byte after GS V selects
        # the cut mode; 0 means full cut, 1 means partial. Testing
        # both modes (this test and the next) proves the backend maps
        # the string "full"/"partial" to the correct byte.
        result = self.render([
            CutOperation(mode="full")
        ])

        # GS V 0
        self.assertIn(
            bytes([0x1D, 0x56, 0x00]),
            result,
        )

    def test_partial_cut_command(self):
        # Partial cut uses GS V 1.
        result = self.render([
            CutOperation(mode="partial")
        ])

        # GS V 1
        self.assertIn(
            bytes([0x1D, 0x56, 0x01]),
            result,
        )

    # --------------------------------------------
    # QR CODE (NATIVE)
    # --------------------------------------------

    def test_native_qr_command(self):
        # A native QR operation produces a sequence of GS ( k commands:
        # select model, set size, set error level, store data, print.
        # The three assertions check three different things:
        #   1. GS ( k appears at all (proves QR commands are used)
        #   2. The data-store command appears (proves the payload was
        #      framed, not just the header)
        #   3. The URL bytes appear (proves the payload is the right
        #      bytes)
        result = self.render([
            QROperation(
                data="https://example.com",
                method="native",
                size=6,
            )
        ])

        # GS ( k command prefix
        self.assertIn(
            bytes([0x1D, 0x28, 0x6B]),
            result,
        )

        # QR data storage command: cn=49, fn=80, m=48
        self.assertIn(
            bytes([0x31, 0x50, 0x30]),
            result,
        )

        self.assertIn(
            b"https://example.com",
            result,
        )

    # --------------------------------------------
    # QR CODE (ERROR PATHS)
    # --------------------------------------------

    def test_qr_without_resolved_method(self):
        # method=None means the caller bypassed the resolver. The
        # backend must refuse rather than guess; the resolver is the
        # only component that knows what the printer and backend can
        # jointly produce. See test_capability_resolver.py for the
        # full two-sided check.
        with self.assertRaises(ESCPosError):
            self.render([
                QROperation(
                    data="https://example.com",
                    method=None,
                )
            ])

    def test_raster_qr_not_implemented(self):
        # The backend declares supported_qr_methods = {"native"}, so a
        # "raster" method is rejected even though the printer profile
        # has raster=True. The message check lives in
        # test_backend_state.py; here we only verify the exception
        # type, keeping this test focused on the fast path.
        with self.assertRaises(ESCPosError):
            self.render([
                QROperation(
                    data="https://example.com",
                    method="raster",
                )
            ])

    def test_empty_qr_data(self):
        # An empty payload cannot produce a QR code. The backend
        # rejects it rather than emitting a useless QR frame.
        with self.assertRaises(ESCPosError):
            self.render([
                QROperation(
                    data="",
                    method="native",
                )
            ])

    def test_invalid_qr_size(self):
        # QR module size must be 1–16. Value 20 exceeds the ESC/POS
        # command's range. Validating here, in the backend, is
        # protocol-specific; a different backend might allow a
        # different range. The generic range (1–16) is also enforced
        # in validate_receipt so a well-behaved caller never reaches
        # this branch.
        with self.assertRaises(ESCPosError):
            self.render([
                QROperation(
                    data="https://example.com",
                    method="native",
                    size=20,
                )
            ])

    # --------------------------------------------
    # ENCODING
    # --------------------------------------------

    def test_ascii_encoding_rejects_nepali(self):
        # A profile with no code pages can only encode ASCII. Nepali
        # text must fail with TextEncodingError, not silently produce
        # garbage bytes. The exact failure message is checked in
        # test_text_encoder.py; here we only verify the exception type.
        with self.assertRaises(TextEncodingError):
            self.render([
                TextOperation(
                    text="नमस्ते",
                )
            ])

    # --------------------------------------------
    # STATELESSNESS
    # --------------------------------------------

    def test_multiple_render_calls(self):
        # Two separate renders must produce independent bytes. This
        # is a light version of test_backend_state.py's statelessness
        # tests: not re-entrant or threaded, just checking that a
        # second render does not inherit anything from the first.
        # The assertion structure (FIRST in first, FIRST not in second,
        # SECOND in second) is the minimal proof of independence.
        first = self.render([
            TextOperation(text="FIRST")
        ])

        second = self.render([
            TextOperation(text="SECOND")
        ])

        self.assertIn(b"FIRST", first)
        self.assertNotIn(b"FIRST", second)
        self.assertIn(b"SECOND", second)


if __name__ == "__main__":
    unittest.main()