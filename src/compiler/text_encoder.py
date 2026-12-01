"""
text_encoder.py - turn Python text into code-page-specific bytes.

WHAT IS THIS FILE FOR?
    Thermal printers do not print characters. They print bytes, one
    per character, and a single byte can mean different characters
    depending on which code page (character table) is currently
    selected. The byte 0x82 means "é" on code page 437 but "‚" on code
    page 850. The printer has no way to know which you meant unless
    it is told which page to use.

    This file decides, for each piece of text, which code page is
    needed and what bytes the printer should receive. It does NOT
    emit printer commands: it only produces "runs" (see EncodedRun
    below), which the backend converts into "switch page" commands
    and printable bytes.

    That split is deliberate. This file knows *what* to encode; the
    backend knows *how* to say "switch page" in ESC/POS (or any other
    printer language). Swapping the backend for a ZPL backend would
    not require changing this file, only the way the runs are consumed.

WHERE DOES IT FIT?
    ReceiptIR  (ir/receipt.py)
        -> LayoutEngine       (compiler/layout_engine.py)
        -> RenderPlan         (compiler/render_plan.py)
        -> CapabilityResolver (compiler/capability_resolver.py)
        -> ESCPosBackend      (compiler/escpos_backend.py)
             |
             +-> TextEncoder  (this file)       <- you are here
                    |
                    v
                  bytes, grouped into EncodedRun objects

    The backend calls `encoder.encode(text, current_page)` for each
    piece of text it needs to write. It receives a list of runs and
    emits the appropriate page-switch commands between them. The
    encoder itself knows nothing about ESC/POS command bytes.

HOW DO I USE IT?
    Normally you don't. The backend calls it for you. If you are
    writing a backend, testing the encoder, or debugging a garbled
    character:

        from compiler.text_encoder import TextEncoder

        encoder = TextEncoder(printer_profile.encoding)

        for run in encoder.encode("Café", current_page=None):
            label = run.page.name if run.page else "ASCII"
            print(label, run.data)

    Output for a profile with PC437 and PC858, and no current page:

        PC437 b'Caf\\xe9'

    The encoder does not remember state between calls. The caller
    passes `current_page` in on every call to tell the encoder which
    page the printer is actually on right now. The backend is the
    component that tracks this.

IMPORTANT: THE ENCODER DOES NOT KNOW WHAT A "PRINTER" IS.
    It never opens a socket, never receives a printer profile, and
    never constructs a command. It receives a `PrinterEncoding` (the
    list of code pages) and a `str`, and returns a list of runs. That
    is the entire interface. This is why the encoder can be unit-tested
    without any printer setup, and why a future backend for a different
    protocol would reuse this file unchanged.

IMPORTANT: CHARACTER WIDTH IS ASSUMED SINGLE-BYTE.
    Every code page the profile accepts is validated to be single-byte
    (see printer_profile._check_single_byte_codec). This file relies
    on that: `character.encode(page.codec)` returns exactly one byte
    per character. If a multi-byte codec ever slipped through profile
    validation, the runs would be wrong and the printer would print
    garbage. The profile validator is the guard; this file is the
    consumer of the guarantee.
"""

from dataclasses import dataclass
from typing import List, Optional

from errors import TextEncodingError
from printer.printer_profile import CodePage, PrinterEncoding


# --------------------------------------------------
# NOTE ON CODE PAGES
# --------------------------------------------------
#   A "code page" is a table mapping byte values 0x00-0xFF to
#   characters. Different pages map the same byte to different
#   characters, and different pages can contain different characters
#   entirely. For example:
#
#     Page PC437: has é (at 0x82), has NO euro sign.
#     Page PC850: has é (at 0x82), has NO euro sign.
#     Page PC858: has é (at 0x82), HAS euro sign (at 0xD5).
#
#   So "print é" is possible on any of them; "print €" requires PC858
#   (or a page that happens to contain the euro sign). The encoder's
#   job is to look at each character, choose a page that can print it,
#   and record the choice in the run's `page` field. The backend reads
#   `page` and decides whether to emit a "switch to page X" command.
#
#   Every page switch is 3 bytes on the wire. A naive encoder that
#   switched pages once per character would be correct but wasteful.
#   The encoder below stays on its current page as long as that page
#   can print the next character, then switches only when it must.
#   That is what keeps the byte stream small.


# --------------------------------------------------
# 1. ENCODED RUN
# --------------------------------------------------

@dataclass(frozen=True)
class EncodedRun:
    """
    A stretch of bytes that all belong to one code page.

    A "run" is the encoder's output unit. Encoding "A€B" on PC437
    produces two runs:
        EncodedRun(PC437, b"A")              first char, on PC437
        EncodedRun(PC858, b"\\xd5B")         euro + B, on PC858

    The backend consumes runs in order. Whenever the run's `page`
    differs from the previous run's page, the backend emits a "switch
    page" command first. Runs are never split mid-character: every
    byte in `data` is valid on `page`.

    Attributes:
        page: the code page these bytes are encoded for, or None in
            ASCII-only mode (the profile lists no code pages). None
            means "the printer should already be in a state where
            these bytes are correct" — which, in ASCII-only mode,
            it is (any code page interprets ASCII as ASCII).
        data: the bytes to send. One byte per character (single-byte
            code page guaranteed by profile validation).

    NOTE ON frozen=True
        Instances cannot be modified after creation. That is
        deliberate: a run is a value, not an accumulator. If you need
        different contents, construct a new run. This also means two
        runs with the same fields compare equal with `==`, which is
        what the tests rely on.
    """

    # None means "no page selection": the profile has no code pages
    # and the data is plain ASCII. The backend uses this to decide
    # whether to emit an initial "switch page" command.
    page: Optional[CodePage]
    data: bytes


# --------------------------------------------------
# 2. TEXT ENCODER
# --------------------------------------------------

class TextEncoder:
    """
    Encode text into contiguous runs that the backend can print.

    Bound to one printer's encoding at construction time. To encode for
    a different printer, construct a new TextEncoder with that printer's
    PrinterEncoding. Construction is cheap (just a list copy), so there
    is no reason to reuse one across printers.

    NOTE ON STATELESSNESS
        The encoder holds only `self.pages` (the list of code pages).
        It has no memory of what was encoded previously. The caller
        must pass `current_page` on every `encode()` call to tell the
        encoder which page the printer is actually on right now. This
        is what makes the encoder safe to share between threads and
        between receipts: two calls to `encode()` cannot interfere
        because no state is shared between them.

        The backend tracks `current_page` (see
        escpos_backend._RenderJob.current_page). This class just uses
        the value on each call.
    """

    def __init__(self, encoding: PrinterEncoding):
        """
        Bind this encoder to a printer's code-page list.

        Args:
            encoding: a PrinterEncoding, typically
                `printer_profile.encoding`. The list of code pages is
                copied so that later changes to the profile cannot
                silently change this encoder's behavior.

        Why copy the list and not store a reference? Because the
        profile is a validated dataclass and it should not be mutated
        after construction. Copying here is defensive: if a future
        change allows profile mutation, this encoder still uses the
        pages it was constructed with, which is what the caller
        expects.
        """
        self.pages: List[CodePage] = list(encoding.code_pages)

    @property
    def default_page(self) -> Optional[CodePage]:
        """
        The page to select at the start of a receipt, if any.

        This is the first page in the profile's list. The backend
        calls this once at the start of a receipt and emits a "select
        page" command for the returned page. That ensures the first
        character of the receipt lands on a page the profile intended,
        not on whatever page the printer happened to be on before.

        Returns:
            The first configured page, or None if the profile lists
            no code pages (ASCII-only mode).

        Why the first page? Because the profile lists pages in
        preference order. The user (or profile author) put the page
        they want most first. That is what "preference" means
        elsewhere in this file too (see _find_page).
        """
        return self.pages[0] if self.pages else None

    def encode(
        self,
        text: str,
        current_page: Optional[CodePage] = None
    ) -> List[EncodedRun]:
        """
        Encode text into one or more EncodedRun objects.

        Args:
            text: any Python string, including the empty string.
            current_page: the code page the printer is on right now,
                or None if unknown. Passing the correct page lets the
                encoder stay on it as long as possible, which
                minimizes page switches. If current_page is not in
                this encoder's list of pages, it is treated as None
                (the encoder cannot assume a page it does not
                recognize is safe to use).

        Returns:
            A list of EncodedRun objects, one per contiguous stretch
            of text that uses the same page. The empty string returns
            an empty list (not a list with one empty run).

        Raises:
            TextEncodingError: if a character cannot be encoded on any
                of the profile's code pages. The message names the
                codepoint (U+XXXX) and the pages tried.

        NOTE ON WHY THE ENCODER STAYS ON THE CURRENT PAGE
            When encoding "A€B é" starting on PC437:
              "A"  -> PC437 can encode it, stay. Run 1 = "A".
              "€"  -> PC437 cannot. Switch to PC858 (first page that
                      can). Run 1 flushes. Run 2 starts.
              "B"  -> PC858 can encode it, stay on PC858. Do NOT
                      switch back to PC437. Run 2 continues.
              " "  -> PC858 can. Stay.
              "é"  -> PC858 can. Stay. Run 2 flushes.
            Result: two runs, not three or five. The rule is "use the
            current page if it can, otherwise find one that can, and
            then stay on the new page". Switching back would produce
            the same printed result but with more bytes on the wire.

            A buggy implementation that "preferred" the first page
            whenever possible would produce three runs (A, €, B é).
            The test test_page_is_switched_only_when_needed pins the
            two-run behavior, which is why that test asserts on the
            exact list of runs and not just "the output decodes
            correctly".
        """

        # ASCII-only mode: no code pages configured. This path
        # produces exactly one run with page=None (or none for an
        # empty string), and any non-ASCII character raises.
        if not self.pages:
            return self._encode_ascii_only(text)

        runs = []
        # Reuse the printer's known page first; this avoids switching
        # away from a page that can already encode the next characters.
        #
        # If current_page is not one of our pages, treat it as None.
        # This is defensive: the backend should always pass a valid
        # page, but if a caller smuggles in a page from a different
        # profile, using it could produce bytes the printer cannot
        # interpret.
        if current_page is not None and current_page not in self.pages:
            current_page = None

        page = current_page

        # `pending` accumulates bytes for the current run. Using a
        # bytearray rather than a list of single bytes is a small but
        # real win: bytearray.extend is amortised O(1), the buffer
        # grows in place, and the final bytes(pending) conversion is
        # one allocation instead of N.
        pending = bytearray()

        for character in text:

            # Can the current page encode this character? If yes,
            # keep accumulating. If no (data is None), we need to
            # find a page that can.
            data = (
                self._encode_character(page, character)
                if page is not None
                else None
            )

            if data is None:
                new_page, data = self._find_page(character)

                # Finish the current run before changing pages so the
                # backend can emit the page-selection command in order.
                # Order matters: the switch command must precede the
                # character encoded on the new page, or the printer
                # interprets that character on the old page.
                if pending:
                    runs.append(EncodedRun(page, bytes(pending)))
                    pending = bytearray()

                page = new_page

            pending.extend(data)

        # Flush the last run. If `pending` is empty, `text` was empty
        # (returned [] above), or every character was consumed exactly
        # at a page boundary. Either way, an empty final run would
        # just be noise.
        if pending:
            runs.append(EncodedRun(page, bytes(pending)))

        return runs

    # -----------------------------------------

    @staticmethod
    def _encode_character(page: CodePage, character: str):
        """
        Try to encode one character using one page.

        Returns the encoded bytes (always exactly one byte, because
        the profile validator guarantees single-byte codecs), or None
        if this page cannot represent the character.

        "Cannot represent" is signalled by UnicodeEncodeError, which
        is what Python's str.encode raises when a character is outside
        the codec's repertoire. Using exceptions rather than a
        try/except around a separate check is the idiomatic Python way;
        the exception is expected and cheap.

        Why catch just UnicodeEncodeError? Because that is the only
        failure mode for single-byte codecs. A future multi-byte codec
        (which the profile validator rejects) would not raise here
        but would return multiple bytes, silently breaking the
        single-byte assumption. That failure mode is prevented
        upstream by profile validation, not here.
        """
        try:
            return character.encode(page.codec)
        except UnicodeEncodeError:
            return None

    def _find_page(self, character: str):
        """
        Find a page that can encode this character, and return
        (page, encoded_bytes).

        Called only when the current page cannot encode the character.
        The search order is the profile's order, which is the user's
        stated preference. Returns the first page that can encode it,
        or raises TextEncodingError if none can.

        Raises:
            TextEncodingError: with a message naming the codepoint and
                every page tried. The page names come from the profile,
                so a caller who added a page to the profile will see it
                in the list, and a caller who has no page that can
                encode the character can see exactly which pages were
                considered.
        """
        # Page order is the profile's preference when several pages
        # can represent the same character.
        for page in self.pages:
            data = self._encode_character(page, character)

            if data is not None:
                return page, data

        # No page can represent this character. The message includes
        # the codepoint (unambiguous) and the page names (actionable:
        # "add PC858 to the profile to print the euro sign").
        raise TextEncodingError(
            f"Cannot print {character!r} (U+{ord(character):04X}): "
            f"none of the printer's code pages can represent it. "
            f"Pages tried: {[page.name for page in self.pages]}."
        )

    @staticmethod
    def _encode_ascii_only(text: str) -> List[EncodedRun]:
        """
        Encode text when the profile has no code pages.

        With no code pages, the only safe characters are ASCII. Every
        byte of `text` must be < 0x80. Non-ASCII raises
        TextEncodingError with a message pointing at the profile
        configuration (the fix is "add code pages to the profile",
        not "change your text").

        Returns a single EncodedRun with page=None. That tells the
        backend "do not emit any page selection command": in
        ASCII-only mode the printer is on some page already (its
        boot-up page), and for ASCII text that page does not matter
        because every code page agrees on ASCII.

        Empty text returns [] (no runs), not [EncodedRun(None, b"")].
        The empty-run form would be harmless but the empty list is
        clearer about "there was nothing to encode".
        """
        try:
            data = text.encode("ascii")
        except UnicodeEncodeError as error:
            # `error.start` is the byte index of the first character
            # that could not be encoded. Pulling that specific
            # character out produces a much better message than "some
            # character was not ASCII".
            character = text[error.start]

            raise TextEncodingError(
                f"Cannot print {character!r} (U+{ord(character):04X}): "
                f"the printer profile lists no code pages, so only "
                f"ASCII text can be printed. Add code pages to the "
                f"profile's encoding section."
            ) from error

        # The `if data else []` handles the empty input. An empty
        # bytes object is falsy, so this returns [] for empty input
        # and [EncodedRun(None, data)] for non-empty ASCII input.
        return [EncodedRun(None, data)] if data else []