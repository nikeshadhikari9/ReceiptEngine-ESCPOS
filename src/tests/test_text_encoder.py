"""
test_text_encoder.py - verify text-to-code-page-byte encoding.

WHAT IS THIS FILE FOR?
    The encoder is the part of the pipeline that turns a Python string
    into bytes, choosing which code page (character table) each stretch
    of text belongs to. It returns a list of `EncodedRun` objects, where
    each run is "bytes that all belong to one page".

    The encoder's two rules:
      1. Stay on the current page as long as it can print the next
         character. Do not switch needlessly.
      2. When you must switch, use the first page in the profile that
         can print the character.

    Both rules are about efficiency and correctness. Rule 1 matters
    because every page switch is a command on the wire; a page switch
    per character would work but be wasteful. Rule 2 matters because
    the profile's page order is the user's stated preference.

WHAT IS BEING VERIFIED?
    * ASCII-only mode (no code pages): pure ASCII, no page selection.
    * Profile with code pages: the first page is chosen as default.
    * Current page is preferred: a page that can encode the next
      character is used without switching.
    * Switching only when necessary: the encoder emits a switch only
      when the current page cannot encode the next character.
    * The printer stays on the newly-chosen page after a switch, even
      for characters the old page could have encoded. This is more
      efficient than switching back.
    * No-page-can-encode error: a character outside every page's
      repertoire raises TextEncodingError with a message naming the
      codepoint and the pages tried.
    * Statelessness: the encoder does not remember the previous call's
      last page; the caller must pass `current_page` explicitly.

WHY THE SPECIFIC RUN SPLITS MATTER
    A test like `test_page_is_switched_only_when_needed` asserts on the
    exact number of runs and the exact bytes in each. It would also
    pass with a less efficient encoder that emitted a new run per
    character — as long as the final bytes decoded correctly. But the
    test's job is not "the bytes decode correctly"; it is "the encoder
    chose the minimal set of runs". That property is what makes the
    byte stream small and the packet capture clean.

    If a future refactor changed "stay on current page" to "revert
    to the profile's preferred page after every char", the byte
    output would still decode correctly but this test would fail,
    pointing at the regression.
"""

import unittest

from errors import TextEncodingError, BackendError, ReceiptEngineError
from compiler.text_encoder import TextEncoder, EncodedRun
from printer.printer_profile import PrinterEncoding, CodePage


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

# Two real, common code pages:
#   PC437: classic IBM PC, no euro sign
#   PC858: like PC850 plus the euro sign
# Using real pages (not fabricated ones) means the tests exercise
# actual codec behavior, not just the encoder's logic. cp437 and cp858
# are both available in every Python install.
PC437 = CodePage("PC437", "cp437", 0)
PC858 = CodePage("PC858", "cp858", 19)


def encoder(*pages):
    """
    Build a TextEncoder with the given code pages.

    Called with no arguments, the encoder has no code pages at all
    (ASCII-only mode). Called with PC437, PC858, it has the two pages
    used in most tests below.
    """
    return TextEncoder(PrinterEncoding(code_pages=list(pages)))


# --------------------------------------------------
# TESTS: ASCII-ONLY MODE (NO CODE PAGES)
# --------------------------------------------------

class TestAsciiOnlyProfile(unittest.TestCase):
    """
    A profile with no code pages can print plain ASCII, nothing else.

    This is the "safest default" behavior: a profile that declares no
    pages must not surprise anyone by emitting a "switch page" command
    to a page the user never configured. Non-ASCII text is rejected
    loudly rather than silently producing wrong bytes.
    """

    def test_ascii_text(self):
        # Pure ASCII passes through. The run's `page` is None, which
        # tells the backend "do not emit any switch command". This is
        # the whole point of the None sentinel: a "no pages" profile
        # produces a "no pages" run.
        runs = encoder().encode("Hello 123")
        self.assertEqual(runs, [EncodedRun(None, b"Hello 123")])

    def test_empty_text_gives_no_runs(self):
        # An empty string produces an empty list, not a list with one
        # empty run. The backend's loop would produce identical bytes
        # either way (nothing), but the empty list is more honest
        # about "there was nothing to encode".
        self.assertEqual(encoder().encode(""), [])

    def test_non_ascii_is_rejected_with_advice(self):
        # Non-ASCII fails with an informative message. The message must
        # contain:
        #   "U+00E9" — the codepoint of the offending character
        #   "code pages" — a hint about how to fix it
        # A message that just said "cannot encode" would leave the
        # caller guessing whether the problem is the character or the
        # profile configuration.
        with self.assertRaises(TextEncodingError) as context:
            encoder().encode("Caf\u00e9")

        message = str(context.exception)
        self.assertIn("U+00E9", message)
        self.assertIn("code pages", message)

    def test_no_default_page(self):
        # A profile with no code pages has no default page. This is
        # what makes ASCII-only mode work: the backend calls
        # `encoder.default_page` and gets None, so it does not emit
        # any "select page" command at startup.
        self.assertIsNone(encoder().default_page)


# --------------------------------------------------
# TESTS: PROFILE WITH CODE PAGES
# --------------------------------------------------

class TestProfileWithCodePages(unittest.TestCase):
    """
    When the profile has code pages, the encoder must choose pages
    minimally and correctly.

    The two-page setup (PC437, PC858) is chosen so that:
      * PC437 can encode é but not €
      * PC858 can encode both
    This makes the "switch only when needed" tests meaningful: they
    can construct inputs where the current page is sufficient, where
    it is not, and where the choice between pages matters.
    """

    def test_default_page_is_the_first_listed(self):
        # The first page in the profile's list is the default. This is
        # the page the backend selects at the start of the receipt, so
        # the first non-page-switching character lands on a page the
        # caller intended.
        self.assertEqual(encoder(PC437, PC858).default_page, PC437)

    def test_plain_text_uses_the_current_page(self):
        # With PC437 as the current page, plain ASCII is encoded on
        # PC437 without any switch. This is the "stay on current page"
        # rule at its simplest: the page is passed in, and the encoder
        # uses it because it can encode the input.
        runs = encoder(PC437, PC858).encode("Hello", PC437)
        self.assertEqual(runs, [EncodedRun(PC437, b"Hello")])

    def test_accented_letter_is_encoded_with_the_codec(self):
        # "é" is representable in cp437. The run's `data` must be the
        # codec's encoding of the character, not its Unicode codepoint
        # or its UTF-8 bytes. This is the trust-boundary test for
        # character encoding: the bytes going to the printer must
        # match the selected codec, not any other representation.
        runs = encoder(PC437, PC858).encode("Caf\u00e9", PC437)
        self.assertEqual(runs, [EncodedRun(PC437, "Caf\u00e9".encode("cp437"))])

    def test_page_is_switched_only_when_needed(self):
        # Input: "A" + "€" + "B" + " " + "é", current page PC437.
        #
        # Encoding:
        #   "A"  -> PC437 can encode it, no switch. Run 1 starts.
        #   "€"  -> PC437 cannot. Switch to PC858 (first page that can).
        #           Run 1 flushes (just "A").
        #   "B"  -> PC858 can encode it. Stay on PC858. Run 2 accumulates.
        #   " "  -> PC858 can. Stay.
        #   "é"  -> PC858 can. Stay.
        #           Run 2 flushes.
        #
        # Result: [EncodedRun(PC437, b"A"), EncodedRun(PC858, "€B é")]
        #
        # The KEY behavioral point: after the switch to PC858, the
        # encoder does NOT switch back to PC437 for "B" or "é". Staying
        # on PC858 is more efficient (one switch instead of three) and
        # produces the same printed result.
        #
        # A buggy encoder that "preferred" PC437 whenever possible would
        # produce 3 runs here: A, €, B é. The test pins the 2-run
        # minimal version.
        runs = encoder(PC437, PC858).encode("A\u20acB \u00e9", PC437)

        self.assertEqual(runs, [
            EncodedRun(PC437, b"A"),
            # After the switch the printer STAYS on PC858, because
            # PC858 can print the rest of the text too.
            EncodedRun(PC858, "\u20acB \u00e9".encode("cp858")),
        ])

    def test_printer_stays_on_its_current_page(self):
        # If the current page can encode the input, no switch happens
        # at all. This is the same as test_plain_text_uses_the_current_page
        # but with PC858 as the current page, to prove the encoder
        # does not have a "prefer PC437" bias.
        runs = encoder(PC437, PC858).encode("ab", PC858)
        self.assertEqual(runs, [EncodedRun(PC858, b"ab")])

    def test_first_listed_page_is_preferred_when_none_is_current(self):
        # With no current page (None), the encoder uses the first page
        # in the profile that can encode the character. "é" exists in
        # both pages, but PC437 is listed first, so it wins.
        #
        # This test's purpose is to pin the "no current page" fallback
        # behavior: when there is no established page, use preference
        # order, not some arbitrary or last-used page.
        runs = encoder(PC437, PC858).encode("\u00e9", None)
        self.assertEqual(runs[0].page, PC437)

    def test_starting_without_a_current_page_still_works(self):
        # Same as above, but with a character that ONLY PC858 can
        # encode. The encoder must find PC858 even though it is not
        # first. This proves that "first listed" means "first listed
        # that can encode", not "always pick the first".
        runs = encoder(PC437, PC858).encode("\u20ac", None)
        self.assertEqual(runs, [EncodedRun(PC858, "\u20ac".encode("cp858"))])

    def test_character_no_page_can_print_is_rejected(self):
        # The rupee sign (U+20B9) is in neither cp437 nor cp858. The
        # encoder must raise, and the message must identify:
        #   - the codepoint (U+20B9)
        #   - every page tried (PC437, PC858)
        # Both are needed for the caller to fix the problem: knowing
        # the codepoint tells them "which character", knowing the
        # pages tells them "what to add to the profile".
        with self.assertRaises(TextEncodingError) as context:
            encoder(PC437, PC858).encode("Total \u20b9 5", PC437)

        message = str(context.exception)
        self.assertIn("U+20B9", message)
        self.assertIn("PC437", message)
        self.assertIn("PC858", message)

    def test_nepali_text_is_rejected_with_a_clear_error(self):
        # Same as above but with Devanagari characters, which are even
        # more clearly outside both code pages. This pins that the
        # rejection works for multi-character non-Latin text, not just
        # for isolated punctuation. The message must include the
        # codepoint of the FIRST offending character (न, U+0928).
        with self.assertRaises(TextEncodingError) as context:
            encoder(PC437, PC858).encode("\u0928\u092e\u0938\u094d\u0924\u0947")

        self.assertIn("U+0928", str(context.exception))

    def test_encoder_can_be_reused(self):
        # The encoder has no per-call state. Calling encode() twice
        # with the same input produces the same output. This is the
        # statelessness property (the caller is responsible for
        # tracking `current_page` between calls; the encoder does not).
        #
        # A buggy encoder that remembered the last successful page
        # internally would still pass this test (both calls start
        # from PC437), so this test is not sufficient proof of
        # statelessness. It IS sufficient proof that the encoder is
        # not *mutated* by a call. The full statelessness proof is in
        # test_backend_state.py.
        enc = encoder(PC437, PC858)
        first = enc.encode("\u20ac", PC437)
        second = enc.encode("\u20ac", PC437)
        self.assertEqual(first, second)


# --------------------------------------------------
# TESTS: ERROR HIERARCHY
# --------------------------------------------------

class TestErrorFamily(unittest.TestCase):
    """
    TextEncodingError is a kind of BackendError.

    This means a caller who catches BackendError also catches
    TextEncodingError, while a caller who wants to specifically handle
    "the printer cannot print this character" can catch
    TextEncodingError directly. The class docstring is short because
    the assertions are self-documenting.
    """

    def test_text_encoding_error_is_a_backend_error(self):
        # Two-level check:
        #   TextEncodingError -> BackendError   (immediate parent)
        #   TextEncodingError -> ReceiptEngineError  (transitive)
        # The first assertion proves the classification ("this is a
        # backend failure"); the second proves the base-class
        # guarantee ("catch ReceiptEngineError to catch everything").
        self.assertTrue(issubclass(TextEncodingError, BackendError))
        self.assertTrue(issubclass(TextEncodingError, ReceiptEngineError))


if __name__ == "__main__":
    unittest.main()