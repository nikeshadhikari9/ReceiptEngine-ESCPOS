"""
test_backend_encoding.py - verify text and QR encoding to code pages.

WHAT IS THIS FILE FOR?
    The encoder is the part of the backend that decides which code page
    each character of text belongs to, and it is the part most likely to
    produce silently-wrong output: a receipt that prints "Café" as
    "CafÃ©" because the wrong page was chosen, and no exception to say
    so. These tests assert on the actual bytes the backend produces, so
    a wrong page choice fails the test, not the customer's receipt.

WHAT IS BEING VERIFIED?
    * A profile with no code pages produces pure ASCII and never
      switches pages.
    * A profile with code pages selects the first page at startup,
      uses the profile's page_id values (not Epson's defaults), and
      only switches when the current page cannot encode the next
      character.
    * QR payloads are UTF-8 regardless of printer code pages (scanners
      expect UTF-8, not the printer's display page).
    * The encoder is stateless between render() calls.

WHY THE PAGE NUMBERS ARE UNUSUAL
    PAGE_A uses page_id=7 and PAGE_B uses page_id=42. Epson printers
    really use 0 for PC437 and 2 for PC850, but the backend must not
    hard-code those. If it did, the profile's page_id values would be
    silently ignored and printers that use non-Epson page ids would
    get the wrong table. Using unusual ids here catches that class of
    bug: if the backend ever hard-codes an Epson number, these tests
    fail immediately.
"""

import unittest

from errors import TextEncodingError
from compiler.escpos_backend import ESCPosBackend
from compiler.render_plan import (
    RenderPlan,
    TextOperation,
    ColumnsOperation,
    RenderLine,
    RenderColumn,
    QROperation,
)
from printer.printer_profile import (
    PrinterProfile,
    PrinterIdentification,
    PrinterMedia,
    PrinterCapabilities,
    PrinterEncoding,
    CodePage,
    PrinterLayout,
)

# The two ESC/POS command prefixes these tests assert on. Keeping them
# as named constants rather than inline bytes means a reader sees
# "ESC_T" and immediately knows what is being searched for.
ESC_T = b"\x1bt"          # ESC t : select code page
ESC_AT = b"\x1b@"         # ESC @ : initialize printer


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def make_profile(*pages):
    """
    Build a printer profile with the given code pages.

    Called with no arguments, the profile has no code pages at all
    (ASCII-only mode). That is the state every other test is a
    variation on.
    """
    return PrinterProfile(
        printer_id="printer_001",
        identification=PrinterIdentification("ANY", "ANY"),
        media=PrinterMedia(80, 576, 48),
        capabilities=PrinterCapabilities(qr_code=True, cutting=True),
        encoding=PrinterEncoding(code_pages=list(pages)),
        supported_transports=["network"],
        layout=PrinterLayout(0, 0),
    )


def render(profile, *operations):
    """
    Compile the operations to ESC/POS bytes using the given profile.

    A thin wrapper around ESCPosBackend.render so each test can focus
    on its assertion instead of the plan-construction boilerplate.
    """
    plan = RenderPlan(printer_id="printer_001", operations=list(operations))
    return ESCPosBackend().render(plan, profile)


# Page numbers here are deliberately NOT Epson's: the backend must use
# whatever numbers the profile says. PAGE_A uses cp437 (which cannot
# encode the euro sign) and PAGE_B uses cp858 (which can). This pair is
# what makes the "switch only when needed" tests meaningful: cp437
# stays for ASCII and é, cp858 kicks in for €.
PAGE_A = CodePage("PAGE_A", "cp437", 7)
PAGE_B = CodePage("PAGE_B", "cp858", 42)


# --------------------------------------------------
# TESTS: NO CODE PAGES (ASCII-ONLY MODE)
# --------------------------------------------------

class TestAsciiOnlyProfile(unittest.TestCase):
    """
    When the profile lists no code pages, only ASCII is printable and
    no page-switch command is ever emitted.

    This is the "safe default" behaviour: a profile that does not
    declare any pages must not surprise anyone by switching to a page
    that was never configured.
    """

    def test_no_code_page_command_is_sent(self):
        # The key assertion: no ESC t anywhere in the output. A caller
        # with an ASCII-only profile should get pure ASCII bytes.
        output = render(make_profile(), TextOperation(text="Hello"))

        self.assertNotIn(ESC_T, output)
        self.assertIn(b"Hello", output)

    def test_non_ascii_text_is_rejected(self):
        # Without code pages, non-ASCII must fail loudly rather than
        # silently produce wrong bytes. The test only checks the
        # exception type, not the message, so the message can be
        # improved without breaking this test.
        with self.assertRaises(TextEncodingError):
            render(make_profile(), TextOperation(text="Caf\u00e9"))


# --------------------------------------------------
# TESTS: PROFILE WITH CODE PAGES
# --------------------------------------------------

class TestProfileWithCodePages(unittest.TestCase):
    """
    When code pages are present, the first is selected at startup, the
    backend honours the profile's page_id values, and it only switches
    pages when the current one cannot encode the next character.

    The "only switches when needed" property is important because every
    page switch is a command on the wire, and a backend that switched
    on every character would work but be needlessly slow and noisy in a
    packet capture.
    """

    def test_first_page_is_selected_right_after_initialize(self):
        # The output must begin with ESC @ (initialize) followed
        # immediately by ESC t 7 (select PAGE_A). Nothing else is
        # allowed between them: the printer must be told which page
        # to use before any text arrives, or the first character
        # would be decoded against whatever page the printer
        # happened to be on.
        output = render(
            make_profile(PAGE_A, PAGE_B), TextOperation(text="Hi")
        )

        self.assertTrue(output.startswith(ESC_AT + ESC_T + bytes([7])))

    def test_page_numbers_come_from_the_profile(self):
        # The euro sign forces a switch to PAGE_B (cp858). If the
        # backend hard-coded Epson's id 2 for PC850/PC858 instead of
        # using PAGE_B.page_id=42, this assertion would fail with
        # ESC t 2, catching the bug immediately.
        output = render(
            make_profile(PAGE_A, PAGE_B), TextOperation(text="\u20ac")
        )

        self.assertIn(ESC_T + bytes([42]), output)

    def test_page_switch_happens_before_the_character(self):
        # Order matters. If the printer saw the euro byte before the
        # switch command, it would interpret the byte on the old page
        # (producing the wrong character) and then switch pages. The
        # assertion checks that the index of the switch is strictly
        # less than the index of the encoded euro.
        euro = "\u20ac".encode("cp858")

        output = render(
            make_profile(PAGE_A, PAGE_B), TextOperation(text="\u20ac")
        )

        switch = output.index(ESC_T + bytes([42]))
        self.assertLess(switch, output.index(euro, switch))

    def test_text_that_fits_the_first_page_causes_no_switch(self):
        # "Café" is fully encodable in cp437 (PAGE_A). The output
        # should contain exactly one ESC t (the initial page
        # selection) and no more. If the backend switched to PAGE_B
        # for any reason, this would fail.
        output = render(
            make_profile(PAGE_A, PAGE_B),
            TextOperation(text="Caf\u00e9"),
        )

        self.assertEqual(output.count(ESC_T), 1)
        self.assertIn("Caf\u00e9".encode("cp437"), output)

    def test_selected_page_is_remembered_between_operations(self):
        # Two operations, each containing the euro sign. The first
        # operation switches to PAGE_B. The second must NOT switch
        # again: PAGE_B is already selected, and it can encode the
        # second euro sign too. Count of switch-to-42 must be 1, and
        # total count of ESC t (initial + switch) must be 2.
        output = render(
            make_profile(PAGE_A, PAGE_B),
            TextOperation(text="\u20ac1"),
            TextOperation(text="\u20ac2"),
        )

        # Once for PAGE_A at the start, once (only) for PAGE_B.
        self.assertEqual(output.count(ESC_T + bytes([42])), 1)
        self.assertEqual(output.count(ESC_T), 2)

    def test_columns_use_the_same_encoding(self):
        # The same encoding logic that applies to TextOperation must
        # apply to ColumnsOperation. This is not a redundant test: the
        # columns path goes through _columns, which concatenates cells
        # before encoding them. If that path bypassed the encoder (for
        # example, wrote cells directly), the euro byte would be wrong.
        line = RenderLine(columns=[
            RenderColumn("Caf\u00e9", 10, "left"),
            RenderColumn("\u20ac5", 6, "right"),
        ])

        output = render(
            make_profile(PAGE_A, PAGE_B),
            ColumnsOperation(lines=[line]),
        )

        self.assertIn(ESC_T + bytes([42]), output)
        self.assertIn("\u20ac5".encode("cp858"), output)

    def test_unprintable_character_raises_text_encoding_error(self):
        # Devanagari cannot be encoded in either cp437 or cp858. The
        # encoder must raise rather than silently substitute "?" or
        # drop the character.
        with self.assertRaises(TextEncodingError):
            render(
                make_profile(PAGE_A, PAGE_B),
                TextOperation(text="\u0928\u092e\u0938"),
            )

    def test_each_render_starts_from_a_fresh_page_selection(self):
        # A new render() call is a new _RenderJob, which means a new
        # internal current_page starting at None. Both renders must
        # produce identical bytes, including the initial page switch.
        # If any state leaked between calls, the second render would
        # be missing (or have a different) initial switch.
        profile = make_profile(PAGE_A, PAGE_B)
        backend = ESCPosBackend()

        plan = RenderPlan(
            printer_id="printer_001",
            operations=[TextOperation(text="\u20ac")],
        )

        first = backend.render(plan, profile)
        second = backend.render(plan, profile)

        self.assertEqual(first, second)


# --------------------------------------------------
# TESTS: QR DATA IS UTF-8
# --------------------------------------------------

class TestQrDataIsUtf8(unittest.TestCase):
    """
    QR payloads are encoded as UTF-8 regardless of the printer's code
    pages. This is a deliberate rule: phone scanners decode QR payloads
    as UTF-8 by convention, not with the printer's display code page.
    Encoding the payload with cp437 would produce a QR code that
    scanned to garbage.

    These tests protect that rule against a future refactor that might
    "helpfully" route QR data through the code-page encoder for
    consistency.
    """

    def test_qr_payload_ignores_printer_code_pages(self):
        # The euro and the café acute are both encodable in some code
        # page, but the QR payload must contain their UTF-8 bytes, not
        # their cp-page bytes. The output should contain exactly one
        # ESC t (the initial page selection for text) and no more:
        # QR data does not trigger page switches.
        output = render(
            make_profile(PAGE_A, PAGE_B),
            QROperation(data="Caf\u00e9 \u20b9", method="native"),
        )

        self.assertIn("Caf\u00e9 \u20b9".encode("utf-8"), output)
        # Only the single selection of PAGE_A at the start.
        self.assertEqual(output.count(ESC_T), 1)

    def test_qr_works_even_without_code_pages(self):
        # Even with no code pages (ASCII-only mode), a QR payload with
        # non-ASCII text must still work, because the QR payload is
        # UTF-8 and does not depend on code pages at all. This is the
        # test that proves the two paths are truly independent.
        output = render(
            make_profile(),
            QROperation(data="\u0928\u092e\u0938", method="native"),
        )

        self.assertIn("\u0928\u092e\u0938".encode("utf-8"), output)


if __name__ == "__main__":
    unittest.main()