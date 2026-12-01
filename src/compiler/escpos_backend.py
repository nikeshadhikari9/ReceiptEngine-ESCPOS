"""
escpos_backend.py - turns a resolved RenderPlan into ESC/POS bytes.

WHAT IS THIS FILE FOR?
    The layout engine decides *what* goes on the receipt. The capability
    resolver decides *which method* each operation uses. This file decides
    *how to say that* in the language a thermal printer understands:
    ESC/POS.

    ESC/POS is a stream of bytes, not a document format. There is no
    "draw a line here" primitive; you send escape sequences and printable
    characters in order, and the printer builds the page as it receives
    them. This file is the encoder for that stream.

    After this file runs, the receipt is a single `bytes` object. There
    is nothing left to decide.

WHERE DOES IT FIT?
    ReceiptIR  (ir/receipt.py)
        -> LayoutEngine       (compiler/layout_engine.py)
        -> RenderPlan         (compiler/render_plan.py)
        -> CapabilityResolver (compiler/capability_resolver.py)
        -> ESCPosBackend      (this file)            <- you are here
        -> Transport          (printer/transport.py)

    This is the last stage before the transport. The bytes it returns
    are exactly what goes out over the wire.

HOW DO I USE IT?
    Usually through ReceiptPrinter, which calls the backend for you::

        from printer.receipt_printer import ReceiptPrinter
        printer.print_receipt(receipt)     # the backend runs inside

    If you want the raw bytes without sending them anywhere (for tests,
    for saving to a file, for an emulator preview)::

        from compiler.escpos_backend import ESCPosBackend

        backend = ESCPosBackend()
        data = backend.render(resolved_plan, printer_profile)
        open("receipt.bin", "wb").write(data)

    The bytes are the complete, self-contained receipt. They begin with
    the printer's reset command and end when the plan ends.

IMPORTANT: THE PLAN MUST ALREADY BE RESOLVED.
    This backend assumes the CapabilityResolver has finished. A
    QROperation with `method=None` raises ESCPosError with a message
    pointing at the resolver. This is not defensive: it is the contract.
    The resolver is the only thing that knows what the printer and
    backend can jointly produce; the backend just emits the choice.

IMPORTANT: THERE IS NO RENDER-JOB STATE OUTSIDE THIS FILE.
    See NOTE ON STATELESSNESS below.
"""

from typing import List

from errors import BackendError

from compiler.text_encoder import TextEncoder

from compiler.render_plan import (
    TextOperation,
    ColumnsOperation,
    SeparatorOperation,
    QROperation,
    FeedOperation,
    CutOperation,
)


class ESCPosError(BackendError):
    """
    Raised when an ESC/POS operation cannot be encoded.

    Inherits from BackendError, which inherits from ReceiptEngineError.
    A caller who catches ReceiptEngineError catches this too; a caller
    who wants to distinguish "the engine failed during backend encoding"
    from "the engine failed during layout" can catch ESCPosError
    specifically.
    """
    pass


# The QR methods this backend can really generate. The CapabilityResolver
# reads this (through ESCPosBackend.supported_qr_methods) so it never
# chooses a method the backend cannot produce.
#
# Only "native" today, because the ESC/POS QR command ("GS ( k") is the
# only way this backend knows how to print a QR code. When raster QR is
# implemented (draw the QR as a bitmap, send it with "GS v 0"), add
# "raster" to this set. The resolver already knows what to do with the
# extra entry: it will start choosing raster when the printer supports
# it and native is unavailable.
SUPPORTED_QR_METHODS = frozenset({"native"})


class ESCPosBackend:
    """
    Public entry point. Stateless: safe to share between threads.

    NOTE ON STATELESSNESS
        This object has one class attribute (`supported_qr_methods`,
        which is a constant) and one instance method (`render`, which
        creates a fresh `_RenderJob` each call and returns a fresh
        `bytes` object). It stores nothing about any specific receipt.

        That is deliberate. If it stored anything per-receipt (a
        buffer, a code page, a bold flag), two threads rendering two
        receipts at the same time would corrupt each other's output.
        As written, any number of threads can call `render` on the same
        backend object with no locking and no interference.

        If you ever need a variant that carries extra configuration
        (e.g. an alternate command set for a clone), add configuration
        as read-only attributes in __init__; never add per-receipt
        state to this class. Per-receipt state lives in _RenderJob.
    """

    # Read by the CapabilityResolver (see SUPPORTED_QR_METHODS above).
    supported_qr_methods = SUPPORTED_QR_METHODS

    def render(self, render_plan, printer_profile) -> bytes:
        """
        Convert a resolved RenderPlan into ESC/POS bytes.

        Does not communicate with a physical printer. If you want the
        printer to actually print, hand these bytes to a Transport
        (e.g. NetworkTransport.send()).

        Args:
            render_plan: a RenderPlan whose operations are already
                resolved. QROperations must have .method set.
            printer_profile: a PrinterProfile. Used for the code page
                list and (indirectly) for the printer_id.

        Returns:
            The complete receipt as bytes, starting with the printer
            reset command and ending when the plan's last operation
            finishes.

        Raises:
            ESCPosError: if any operation cannot be encoded, or if the
                plan has not been resolved.
        """

        # One _RenderJob per call. This is the entire reason the backend
        # can be shared between threads: every call is fully isolated
        # because every call gets its own job object, its own buffer,
        # and its own encoder. See NOTE ON STATELESSNESS above.
        return _RenderJob(printer_profile).run(render_plan)


class _RenderJob:
    """
    Builds the bytes for ONE receipt.

    Created fresh by every render() call and thrown away afterwards, so
    it can keep its own state (the output buffer, the current code page)
    without affecting any other receipt. This class exists so that
    ESCPosBackend can stay stateless while still having somewhere to
    accumulate bytes during a render.

    You never create a _RenderJob yourself; the leading underscore marks
    it as internal to this module. If you find yourself needing one
    outside this file, you probably want ESCPosBackend.render() instead.
    """

    # ESC (0x1B) and GS (0x1D) introduce almost every ESC/POS command.
    # LF (0x0A) is the "line feed" that ends a physical line of text.
    # These are constants, not configuration; changing them would make
    # the output not be ESC/POS.
    ESC = 0x1B
    GS = 0x1D
    LF = 0x0A

    def __init__(self, printer_profile):

        # bytearray, not bytes: we grow it one operation at a time.
        # `bytes` is immutable, so appending would require O(n) copies
        # per operation. `bytearray` is mutable and amortised O(1) per
        # append. We convert to `bytes` once at the end of run().
        self.output = bytearray()

        # Decides which code page each piece of text needs. The encoder
        # is per-job because it holds a "what page is the printer on?"
        # notion internally, which belongs to one receipt, not to the
        # backend.
        self.encoder = TextEncoder(printer_profile.encoding)

        # The code page the printer is currently on (None = unknown or
        # none selected). Kept in sync with what has actually been sent
        # to the printer via _select_code_page. The encoder consults
        # this so it can avoid sending redundant "switch page" commands.
        self.current_page = None

    def run(self, render_plan) -> bytes:
        """
        Walk the plan and emit bytes for each operation.

        Returns the complete receipt as bytes. The buffer is converted
        from bytearray to bytes exactly once, at the end, so that the
        returned object is immutable and safe to hand to any transport
        or caller.
        """

        # Initialize printer (this also resets its code page)
        self._initialize()

        # Select the profile's first code page, if it lists any.
        # This is what makes the first character after this line
        # printable without an extra page-switch command: the printer is
        # already on the profile's preferred page. If the profile has no
        # code pages, we leave the printer on whatever page it boots
        # with (which is plain ASCII); the encoder will reject anything
        # non-ASCII in that case.
        default_page = self.encoder.default_page

        if default_page is not None:
            self._select_code_page(default_page)

        # Process operations in order. The order of operations in the
        # plan is the order of output bytes is the order on paper.
        # Type dispatch below covers every operation type the plan can
        # contain; the else-branch is a safety net for a future op type
        # that this backend has not been taught yet.
        for operation in render_plan.operations:

            if isinstance(operation, TextOperation):
                self._text(operation)

            elif isinstance(operation, ColumnsOperation):
                self._columns(operation)

            elif isinstance(operation, SeparatorOperation):
                self._separator(operation)

            elif isinstance(operation, QROperation):
                self._qr(operation)

            elif isinstance(operation, FeedOperation):
                self._feed(operation)

            elif isinstance(operation, CutOperation):
                self._cut(operation)

            else:
                # A clear error here is much better than silently
                # skipping the operation, which would print an
                # incomplete receipt.
                raise ESCPosError(
                    f"Unsupported operation: "
                    f"{type(operation).__name__}"
                )

        # Convert the mutable buffer to immutable bytes once. After
        # this line, the buffer cannot be appended to, and the returned
        # object is safe to share.
        return bytes(self.output)

    # -----------------------------------------
    # LOW-LEVEL COMMAND WRITER
    # -----------------------------------------

    def _write(self, data: bytes):
        """
        Append raw bytes to the output buffer.

        Use this for data that is not part of a command: the visible
        characters of text, the payload of a QR code. Use _command()
        for the byte sequences that the printer interprets as "do
        something".
        """
        self.output.extend(data)

    def _command(self, *values: int):
        """
        Append a sequence of bytes that the printer will interpret as
        one command (or one command prefix).

        Each argument must be an int 0–255. varargs rather than a list
        so that callers can write the command inline:

            self._command(self.ESC, 0x40)               # ESC @
            self._command(self.GS, 0x28, 0x6B, ...)     # GS ( k ...

        Python packs the ints into the buffer in order. We do not
        validate the range; callers inside this module always pass
        valid bytes, and a 300 would be silently truncated by bytearray
        anyway, which is exactly the sort of bug you would rather
        notice with a test than with a printer.
        """
        self.output.extend(values)

    def _write_text(self, text: str):
        """
        Encode text with the printer's code pages and write it,
        switching code page whenever the text needs it.

        The heavy lifting is in TextEncoder. This method is the bridge
        between "a Python string" and "bytes that the printer will
        actually print as that string". It may emit multiple "switch
        page" commands if the text mixes characters that need different
        pages, and it may emit nothing at all if the string is empty.
        """

        for run in self.encoder.encode(text, self.current_page):

            # `run.page` is None when the profile has no code pages
            # (ASCII-only mode); in that case there is nothing to
            # switch to and `self.current_page` stays as it is.
            if run.page is not None and run.page != self.current_page:
                self._select_code_page(run.page)

            self._write(run.data)

    def _select_code_page(self, page):
        """
        Tell the printer to switch to a code page, and remember that it
        did.

        The printer stays on whatever page was last selected until you
        change it. So we have to track the current page accurately: if
        `self.current_page` is wrong, the encoder will either emit
        unnecessary switches (slow but harmless) or skip needed ones
        (which produces garbled characters).

        The page_id is what the printer protocol uses to identify the
        code page. It comes from the printer profile, because different
        models use different numbers for the same page. Never hard-code
        these in the backend.
        """

        # ESC t n
        # 0x1B 0x74 n
        # Selects code page n (n = page.page_id).
        self._command(self.ESC, 0x74, page.page_id)

        # Keep our mirror of the printer's state in sync.
        self.current_page = page

    # -----------------------------------------
    # INITIALIZATION
    # -----------------------------------------

    def _initialize(self):
        """
        Reset the printer to a known state.

        ESC @ (0x1B 0x40) is the "initialize" command. It clears the
        buffer, resets all styles (bold, alignment, size), resets the
        code page, and puts the printer in its power-on state. Sending
        it at the start of every receipt is what makes individual
        receipts reproducible: whatever the previous receipt left the
        printer in, this one starts from a clean slate.
        """

        # ESC @
        self._command(self.ESC, 0x40)

    # -----------------------------------------
    # TEXT STYLE
    # -----------------------------------------

    def _alignment(self, alignment: str):
        """
        Set text alignment for subsequent output.

        Valid values: "left", "center", "right". Other strings raise
        ESCPosError rather than silently doing nothing, because a
        silently misaligned receipt is harder to debug than an
        exception.
        """

        alignment_values = {
            "left": 0,
            "center": 1,
            "right": 2,
        }

        if alignment not in alignment_values:
            raise ESCPosError(
                f"Unsupported alignment: {alignment}"
            )

        # ESC a n
        # 0x1B 0x61 n
        # Aligns subsequent text: n=0 left, n=1 center, n=2 right.
        self._command(
            self.ESC,
            0x61,
            alignment_values[alignment]
        )

    def _bold(self, enabled: bool):
        """
        Turn bold on or off for subsequent text.

        The printer protocol has separate "bold on" and "bold off"
        commands, not a single "set bold to <bool>". We expose the
        boolean form because that is what the RenderStyle uses, and
        convert to the two underlying commands here.
        """

        # ESC E n
        # 0x1B 0x45 n
        # n=1 enables emphasized (bold) printing, n=0 disables it.
        self._command(
            self.ESC,
            0x45,
            1 if enabled else 0
        )

    def _text_size(self, size: str):
        """
        Set the character size for subsequent text.

        Two of the three sizes are the same physical value today
        (0x11 = double width and double height). "large" and "double"
        are kept as separate names in the IR because the caller may
        want to distinguish them in the future; when that happens, only
        this dict changes.
        """

        size_values = {
            "normal": 0x00,
            "large": 0x11,   # 0x11 = double width, double height
            "double": 0x11,  # same value today; see note above
        }

        if size not in size_values:
            raise ESCPosError(
                f"Unsupported text size: {size}"
            )

        # GS ! n
        # 0x1D 0x21 n
        # Sets the character size. The low nibble is the width
        # multiplier (1-8), the high nibble is the height multiplier
        # (1-8). 0x00 = 1x1, 0x11 = 2x2.
        self._command(
            self.GS,
            0x21,
            size_values[size]
        )

    def _reset_text_style(self):
        """
        Return the printer to its default text style.

        Called after every operation that could change style, so that
        one operation's bold or alignment cannot leak into the next.
        This is what makes operations composable: each one is
        responsible for its own style and for putting the printer back
        the way it found it.
        """
        self._bold(False)
        self._text_size("normal")
        self._alignment("left")

    # -----------------------------------------
    # TEXT OPERATION
    # -----------------------------------------

    def _text(self, operation: TextOperation):
        """
        Write one line of text (possibly wrapped to several lines by
        the layout engine, in which case the plan contains one
        TextOperation per line).

        Sets style, writes the text, ends the line with LF, then resets
        style. The reset is why this method does not need to know what
        the previous operation was.
        """

        style = operation.style

        self._alignment(style.alignment)
        self._bold(style.bold)
        self._text_size(style.size)

        self._write_text(operation.text)

        # End the line. Every TextOperation ends with exactly one LF,
        # regardless of how many characters it wrote. That is what makes
        # a TextOperation a "line" rather than a "piece of text".
        self._command(self.LF)

        # Put the printer back to defaults. Without this, the next
        # operation would inherit this one's bold/alignment/size.
        self._reset_text_style()

    # -----------------------------------------
    # COLUMN OPERATION
    # -----------------------------------------

    def _columns(self, operation: ColumnsOperation):
        """
        Write one table row per RenderLine.

        Each line is a sequence of (text, width, alignment) cells. We
        pad each cell to its exact character width (using the printer's
        fixed-width font), concatenate them into one physical line, and
        write it followed by LF. Wrapping is assumed to have already
        happened in the layout engine.

        NOTE ON WHY WE PAD IN THE BACKEND, NOT IN THE LAYOUT ENGINE
            "Character width" depends on the printer. On an 80 mm
            printer, 34 characters fit in 70% of the line; on a 58 mm
            printer, only 22 do. The layout engine's job is to compute
            those numbers. The backend's job is to turn "this cell has
            width 34 and text 'Chicken Momo'" into 34 characters of
            output (by ljust/rjust/center). Doing it here, in one place,
            keeps the layout engine printer-independent.
        """

        # Column rows are always printed in the default style and
        # alignment. Reset once, before the loop, rather than per row:
        # the previous operation may have left the printer bold, and
        # nothing inside this method changes that.
        self._reset_text_style()

        for line in operation.lines:

            parts = []

            for column in line.columns:

                # These two checks should never fire if the layout
                # engine did its job, but they catch the failure
                # *before* bytes go to the printer, with a clearer
                # message than the printer's response would provide.
                if column.width <= 0:
                    raise ESCPosError(
                        "Column width must be greater than zero"
                    )

                text = column.text

                if len(text) > column.width:
                    raise ESCPosError(
                        f"Column text exceeds allocated width: {text}"
                    )

                # Pad the cell to its exact width. The three .ljust /
                # .rjust / .center methods are the Python-idiomatic way
                # to do this in one line, and they handle multi-byte
                # Unicode correctly for these single-byte code pages.
                if column.alignment == "left":
                    formatted = text.ljust(column.width)

                elif column.alignment == "right":
                    formatted = text.rjust(column.width)

                elif column.alignment == "center":
                    formatted = text.center(column.width)

                else:
                    raise ESCPosError(
                        f"Unsupported column alignment: "
                        f"{column.alignment}"
                    )

                parts.append(formatted)

            # Combine columns into one physical line. Because each cell
            # was padded to exactly its width, the total length is the
            # sum of the widths, which the layout engine guarantees
            # equals the printer's usable width.
            combined_text = "".join(parts)

            # Each row is printed left-aligned regardless of any style
            # set earlier. _reset_text_style() at the top of the method
            # already set this, but keeping the explicit call makes the
            # method's behavior independent of the surrounding context.
            self._alignment("left")

            self._write_text(combined_text)

            # End the line. Like _text, every row ends with exactly one
            # LF, so rows do not accidentally run together.
            self._command(self.LF)

    # -----------------------------------------
    # SEPARATOR OPERATION
    # -----------------------------------------

    def _separator(self, operation: SeparatorOperation):
        """
        Write a horizontal line made of a repeated character.

        The layout engine chooses the character (from the pattern name)
        and the repeat count (which equals the usable width). This
        method just outputs that many copies and ends the line.
        """

        if operation.repeat < 0:
            raise ESCPosError(
                "Separator repeat cannot be negative"
            )

        # A separator is "one character repeated". A string of length 0
        # or 2 would produce something that does not look like a
        # separator; reject early.
        if len(operation.character) != 1:
            raise ESCPosError(
                "Separator must contain exactly one character"
            )

        text = operation.character * operation.repeat

        # Note: _separator does NOT call _reset_text_style(), unlike
        # _text and _columns. That means a separator inherits whatever
        # bold/alignment/size the previous operation left behind. In
        # practice, every _text and _columns resets before returning,
        # so the separator always sees defaults. If you ever add an
        # operation that leaves non-default style, add a reset here.
        self._alignment("left")

        self._write_text(text)

        self._command(self.LF)

    # -----------------------------------------
    # QR CODE OPERATION
    # -----------------------------------------

    def _qr(self, operation: QROperation):
        """
        Write a native ESC/POS QR code.

        Uses the GS ( k command family, which is the standard way to
        print a QR code on ESC/POS printers that support it natively.
        See NOTE ON ESC/POS QR COMMANDS below for the byte-level
        structure.
        """

        # These are contract checks, not defensive programming. The
        # resolver is the only component that knows what the printer
        # and backend can jointly produce. If a QROperation reaches
        # this method unresolved, something is wrong upstream, and the
        # error message says so.
        if operation.method is None:
            raise ESCPosError(
                "QR operation has no method. The plan must be resolved "
                "by the CapabilityResolver before it reaches the backend."
            )

        if operation.method not in SUPPORTED_QR_METHODS:
            raise ESCPosError(
                f"QR method '{operation.method}' is not supported by "
                f"the ESC/POS backend. Supported methods: "
                f"{sorted(SUPPORTED_QR_METHODS)}."
            )

        if not operation.data:
            raise ESCPosError(
                "QR data cannot be empty"
            )

        # The QR module size command takes 1–16. Outside that range
        # the printer would either refuse the command or print
        # something unreadable.
        if not 1 <= operation.size <= 16:
            raise ESCPosError(
                "QR module size must be between 1 and 16"
            )

        self._alignment(operation.alignment)

        # QR data is read by a scanner, not printed with the printer's
        # character tables, so it is always UTF-8. Do not route it
        # through the code-page encoder: that would garble non-ASCII
        # text and produce a QR code that scanners cannot decode.
        try:
            data = operation.data.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ESCPosError(
                f"QR data cannot be encoded as UTF-8: {error}"
            ) from error

        # The command length field is 16 bits. 3 of those bytes are
        # the command header (31 50 30); the rest is the payload. If
        # payload + 3 does not fit in 16 bits, the command cannot be
        # framed.
        if len(data) + 3 > 65535:
            raise ESCPosError(
                "QR data is too large for this command"
            )

        # --------------------------------------
        # NOTE ON ESC/POS QR COMMANDS
        # --------------------------------------
        # Every QR command has the shape:
        #     GS ( k pL pH cn fn m [extra data]
        #
        #   GS ( k   = 0x1D 0x28 0x6B   "start a ( k command"
        #   pL pH    = length of the command body, little-endian
        #   cn       = 0x31 (49)        "QR code" sub-command family
        #   fn       = function within that family
        #   m        = function-specific parameter
        #
        # The 5 QR functions used below:
        #   41 = "select model"       (m = 0x32: model 2)
        #   43 = "set module size"    (m = size)
        #   45 = "set error level"    (m = 0x31: level M)
        #   50 = "store data"         (followed by payload)
        #   51 = "print stored code"
        #
        # Nothing is printed until fn=51; the four commands before it
        # are configuration. This means a half-broken QR setup (e.g.
        # wrong data, wrong size) fails before any paper is used.

        # Select QR model 2
        # GS ( k 04 00 31 41 32 00
        self._command(
            self.GS, 0x28, 0x6B,
            0x04, 0x00,
            0x31, 0x41, 0x32, 0x00
        )

        # Set QR module size
        # GS ( k 03 00 31 43 n
        self._command(
            self.GS, 0x28, 0x6B,
            0x03, 0x00,
            0x31, 0x43, operation.size
        )

        # Set error correction level M
        # GS ( k 03 00 31 45 31
        self._command(
            self.GS, 0x28, 0x6B,
            0x03, 0x00,
            0x31, 0x45, 0x31
        )

        # Store QR data. The payload length counts the 3-byte header
        # (31 50 30) plus the data; that is a quirk of this command.
        payload_length = len(data) + 3

        # Split the length into two bytes, little-endian.
        p_l = payload_length & 0xFF
        p_h = (payload_length >> 8) & 0xFF

        # GS ( k pL pH 31 50 30 data
        self._command(
            self.GS, 0x28, 0x6B,
            p_l, p_h,
            0x31, 0x50, 0x30
        )

        self._write(data)

        # Print QR code
        # GS ( k 03 00 31 51 30
        self._command(
            self.GS, 0x28, 0x6B,
            0x03, 0x00,
            0x31, 0x51, 0x30
        )

        # End the line so the next operation starts cleanly.
        self._command(self.LF)

        # Restore default alignment for whatever comes next.
        self._alignment("left")

    # -----------------------------------------
    # FEED OPERATION
    # -----------------------------------------

    def _feed(self, operation: FeedOperation):
        """
        Push paper forward by N blank lines.

        Common before a cut: the last line of text can be a few
        millimetres above the cutter, so a cut without a feed would
        slice through text. A few feed lines move the text past the
        cutter.
        """

        # The command takes a single byte, so 255 is the maximum. A
        # receipt that needs more than 255 blank lines almost
        # certainly has a bug upstream.
        if not 0 <= operation.lines <= 255:
            raise ESCPosError(
                "Feed lines must be between 0 and 255"
            )

        # ESC d n
        # 0x1B 0x64 n
        # Feeds n lines and (on most printers) prints nothing.
        self._command(
            self.ESC,
            0x64,
            operation.lines
        )

    # -----------------------------------------
    # CUT OPERATION
    # -----------------------------------------

    def _cut(self, operation: CutOperation):
        """
        Cut the paper.

        "Full" cuts all the way through. "Partial" leaves a small tab
        uncut so the receipt stays attached to the printer until
        pulled. The difference is one byte (m=0 vs m=1).
        """

        cut_modes = {
            "full": 0,
            "partial": 1,
        }

        if operation.mode not in cut_modes:
            raise ESCPosError(
                f"Unsupported cut mode: {operation.mode}"
            )

        # GS V m
        # 0x1D 0x56 m
        # m=0: full cut. m=1: partial cut (one point left uncut).
        # Some printers also accept m=48 (0x30) and m=49 (0x31) as
        # "full after feed" variants; the basic form below is the
        # most portable.
        self._command(
            self.GS,
            0x56,
            cut_modes[operation.mode]
        )