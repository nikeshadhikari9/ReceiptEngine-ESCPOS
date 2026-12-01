"""
layout_engine.py - turn a receipt into a printer-aware RenderPlan.

WHAT IS THIS FILE FOR?
    ReceiptIR says WHAT to print. This file decides HOW it fits on the
    paper: where lines break, how wide each column is, how many physical
    lines a long piece of text needs, how long a separator should be.

    It is the first stage that knows about a specific printer. Everything
    before this (ir/) was printer-independent. Everything after it
    (capability_resolver, escpos_backend) speaks to one printer family.
    This file is the boundary.

WHERE DOES IT FIT?
    ReceiptIR  (ir/receipt.py)                    "what to print"
        -> LayoutEngine (this file)               "how it fits"
        -> RenderPlan  (compiler/render_plan.py)  "how it will be laid out"
        -> CapabilityResolver
        -> ESCPosBackend
        -> Transport

    The RenderPlan that comes out has operations measured in *characters*
    (column widths, wrapped lines, separator repeat counts), not in
    printer bytes. The backend is responsible for turning those into
    ESC/POS commands.

HOW DO I USE IT?
    Usually through ReceiptPrinter, which calls the layout engine for you::

        from printer.receipt_printer import ReceiptPrinter
        printer.print_receipt(receipt)     # layout happens inside

    If you want the RenderPlan for inspection or testing::

        from compiler.layout_engine import LayoutEngine

        engine = LayoutEngine()
        plan = engine.layout(receipt, printer_profile)

        for op in plan.operations:
            print(type(op).__name__, op)

IMPORTANT: THE SAME RECEIPT FITS DIFFERENTLY ON DIFFERENT PRINTERS.
    This is the whole point of the "layout" stage. A 70% column is 34
    characters on an 80 mm printer and 22 on a 58 mm one. Text that fits
    on one line on the 80 mm wraps to two on the 58 mm. The RenderPlan
    is the printer-specific answer; ReceiptIR stays the same.
"""

# ceil and floor are used by width arithmetic below. Both take a float
# and return an int: ceil(3.1) == 4, floor(3.1) == 3.
from math import ceil, floor
from typing import List

from errors import LayoutError
from ir.validation import validate_receipt

from ir.receipt import (
    ReceiptIR,
    TextNode,
    ColumnsNode,
    SeparatorNode,
    QRNode,
    FeedNode,
    CutNode,
)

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


class LayoutEngine:
    """
    Convert a ReceiptIR into a RenderPlan for one specific printer.

    The engine is stateless: it stores nothing between calls. That means
    one LayoutEngine can be shared between threads, and the same engine
    can serve an 80 mm printer and a 58 mm printer at the same time
    because the profile is passed in per call.

    The layout is deterministic. Given the same receipt and the same
    profile, `layout` always returns an equivalent RenderPlan. There is
    no randomness and no I/O.
    """

    def layout(
        self,
        receipt: ReceiptIR,
        printer_profile
    ) -> RenderPlan:
        """
        Produce a RenderPlan for `receipt` on `printer_profile`.

        Steps:
          0. Validate the receipt (reject bad data early, with clear
             errors).
          1. Compute the usable character width for this printer.
          2. Create an empty RenderPlan.
          3. Convert each receipt node into one or more operations,
             preserving order.

        Raises:
            InvalidReceiptError: from validate_receipt, if the receipt
                data is malformed.
            LayoutError: if the receipt cannot be laid out on this
                printer (margins too big, columns too narrow, text too
                wide for the printer, and so on).
        """

        # 0. Reject invalid receipt data before doing any work.
        # This is the only place in the whole pipeline that calls
        # validate_receipt, so every stage after this can assume the
        # data is well-formed.
        validate_receipt(receipt)

        # 1. Calculate available printable character width. This is a
        # single number that will be shared by every layout method
        # below. Computing it once avoids recomputing per operation and
        # gives every operation the same notion of "how wide is the
        # paper".
        usable_width = self._calculate_usable_width(printer_profile)

        # 2. Create an empty RenderPlan. The printer_id is set from the
        # profile, not from the receipt; this is the ID of the printer
        # that will print the receipt, not of any printer described in
        # the receipt data.
        render_plan = RenderPlan(
            printer_id=printer_profile.printer_id
        )

        # 3. Process each Receipt IR node in order. The order of nodes
        # is preserved, because the order of nodes in the receipt is
        # the order on paper.
        for node in receipt.nodes:

            if isinstance(node, TextNode):
                # A TextNode can produce MANY operations: one per
                # wrapped line. So the return value is a list and we
                # use extend(), not append().
                operations = self._layout_text(
                    node,
                    usable_width
                )

                render_plan.operations.extend(operations)

            elif isinstance(node, ColumnsNode):
                # A ColumnsNode produces exactly ONE operation, whose
                # .lines list contains however many physical lines the
                # table needs.
                operation = self._layout_columns(
                    node,
                    usable_width
                )

                render_plan.operations.append(operation)

            elif isinstance(node, SeparatorNode):
                operation = self._layout_separator(
                    node,
                    usable_width
                )

                render_plan.operations.append(operation)

            elif isinstance(node, QRNode):
                # QR and feed and cut do not depend on width, so they
                # do not receive it. This makes the dependency explicit:
                # if these methods ever needed width, they would take it
                # as a parameter like the others.
                operation = self._layout_qr(node)

                render_plan.operations.append(operation)

            elif isinstance(node, FeedNode):
                operation = self._layout_feed(node)

                render_plan.operations.append(operation)

            elif isinstance(node, CutNode):
                operation = self._layout_cut(node)

                render_plan.operations.append(operation)

            else:
                # validate_receipt has already rejected unknown node
                # types, so this branch is unreachable in normal use.
                # It exists so that adding a new node class without
                # teaching the layout engine about it fails loudly here,
                # not silently later.
                raise LayoutError(
                    f"Unsupported receipt node: "
                    f"{type(node).__name__}"
                )

        return render_plan


    # --------------------------------------------------
    # WIDTH CALCULATION
    # --------------------------------------------------

    def _calculate_usable_width(self, printer_profile) -> int:
        """
        Return the number of character columns available for content.

        The printer profile has two independent notions of width:
          * `character_columns`  - how many *characters* fit on a line.
          * `printable_width_dots` - how wide the printable area is in
                                     printer dots (the physical unit).

        Margins are given in DOTS (the physical unit), but the layout
        engine works in CHARACTERS. So margins must be converted to
        columns using the "dots per column" ratio this printer uses.

        The ratio is approximate: `printable_width_dots / character_columns`
        is the average width of a character. Printers are monospaced
        for the standard fonts, so this is exact for the default font
        and approximate if a font with different metrics is ever used.

        Margins are rounded UP (ceil) so we never over-allocate width
        to the content and risk overflowing the physical paper.

        NOTE ON WHY ceil, NOT floor
            If we floor the conversion, a 1-dot margin could become 0
            columns. Zero columns of margin means "content can use the
            full width", but the printer physically cannot print on the
            edge. Rounding up makes the estimate conservative: we may
            leave a fraction of a column unused, but we never overflow.
        """

        media = printer_profile.media
        layout = printer_profile.layout

        total_columns = media.character_columns
        printable_dots = media.printable_width_dots

        left_margin = layout.left_margin_dots
        right_margin = layout.right_margin_dots

        # These checks mirror the ones in PrinterProfile.__post_init__,
        # but they are repeated here because this method is a public
        # entry point that might be called on a profile built by hand.
        # A second-line-of-defense here is cheap and turns a confusing
        # downstream error into a clear one at the point of use.
        if total_columns <= 0:
            raise LayoutError(
                "Printer character_columns must be greater than 0"
            )

        if printable_dots <= 0:
            raise LayoutError(
                "Printer printable_width_dots must be greater than 0"
            )

        if left_margin < 0 or right_margin < 0:
            raise LayoutError(
                "Printer margins cannot be negative"
            )

        if left_margin + right_margin >= printable_dots:
            raise LayoutError(
                "Printer margins consume the entire printable width"
            )

        # Approximate dots occupied by one character column. This is the
        # conversion factor between the physical unit (dots) and the
        # layout unit (characters).
        dots_per_column = printable_dots / total_columns

        # Convert physical margins to character columns.
        # ceil ensures we never under-reserve margin space.
        left_columns = ceil(
            left_margin / dots_per_column
        )

        right_columns = ceil(
            right_margin / dots_per_column
        )

        usable_columns = (
            total_columns
            - left_columns
            - right_columns
        )

        # If the margins consumed all the width, there is nothing to
        # print on. Raised here rather than silently returning 0 (which
        # would make every downstream wrap fail with a less obvious
        # error).
        if usable_columns <= 0:
            raise LayoutError(
                "No usable character columns remain"
            )

        return usable_columns


    # --------------------------------------------------
    # TEXT LAYOUT
    # --------------------------------------------------

    def _layout_text(
        self,
        node: TextNode,
        width: int
    ) -> List[TextOperation]:
        """
        Convert a TextNode into one TextOperation per wrapped line.

        A single TextNode can become many operations if its value
        contains explicit newlines or is longer than the line width.

        NOTE ON THE SIZE MULTIPLIER
            Large text takes up more horizontal space per character on
            the printer. A "large" character occupies two character
            cells, so a 48-character line only fits 24 characters of
            large text. The multiplier converts the printer's available
            width into the effective width for THIS piece of text. It
            does NOT affect the text itself; wrapping happens on the
            effective width, and the printer's "double size" command
            makes each character occupy two cells.
        """

        text = node.value

        style = node.style

        # Width multiplier for larger text. If a future style is added
        # (e.g. "triple"), add it here as a key. The default of 1 is
        # used if a caller smuggled in an unknown size (validate_receipt
        # should have rejected it, so this default is a safety net).
        size_multiplier = {
            "normal": 1,
            "large": 2,
            "double": 2,
        }

        multiplier = size_multiplier.get(
            style.size,
            1
        )

        # The effective width for wrapping. Integer division is correct:
        # a 48-cell line fits 24 two-cell characters, with no half
        # character left over (which would be unusable anyway).
        effective_width = width // multiplier

        if effective_width <= 0:
            raise LayoutError(
                "Text style is too large for printer width"
            )

        # Wrap text
        wrapped_lines = self._wrap_text(
            text,
            effective_width
        )

        # Convert each wrapped line into one TextOperation. The wrapped
        # line becomes the operation's text; the operation's style is
        # the original style, so the printer's "double size" command
        # still applies to it. The layout engine's job is only to make
        # sure each line *fits*; how large it prints is the backend's
        # concern.
        operations = []

        for line in wrapped_lines:

            # A new RenderStyle is constructed per line rather than
            # shared across all lines. This is defensive: it means no
            # two TextOperations ever share the same style object, so if
            # someone later mutates one, it cannot leak into another.
            # Costs one dataclass per line, which is negligible.
            render_style = RenderStyle(
                alignment=style.alignment,
                bold=style.bold,
                size=style.size
            )

            operations.append(
                TextOperation(
                    text=line,
                    style=render_style
                )
            )

        return operations


    # --------------------------------------------------
    # COLUMN LAYOUT
    # --------------------------------------------------

    def _layout_columns(
        self,
        node: ColumnsNode,
        width: int
    ) -> ColumnsOperation:
        """
        Convert a ColumnsNode into one ColumnsOperation.

        The operation contains a list of RenderLines. The number of
        lines is determined by the tallest column: if the first column
        wraps to 3 lines and the second fits on 1, the result is 3
        RenderLines, and the second column contributes empty cells on
        lines 2 and 3. This keeps the table rectangular.
        """

        columns = node.columns

        if not columns:
            raise LayoutError(
                "ColumnsNode contains no columns"
            )

        # 1. Calculate each column's allocated width. This is where the
        # percentages become real character counts.
        column_widths = self._calculate_column_widths(
            columns,
            width
        )

        # 2. Wrap each column's text independently, using that column's
        # own width. A narrow column's text wraps to more lines; a wide
        # column's text may fit on one. The result is a list per column
        # of that column's text on each physical line.
        wrapped_columns = []

        for column, allocated_width in zip(
            columns,
            column_widths
        ):

            wrapped_text = self._wrap_text(
                column.value,
                allocated_width
            )

            wrapped_columns.append(
                wrapped_text
            )

        # 3. Find the number of physical lines required. The tallest
        # column decides: if any column needs 3 lines, the whole row
        # needs 3 lines so all cells stay aligned.
        line_count = max(
            len(column_lines)
            for column_lines in wrapped_columns
        )

        # 4. Build physical RenderLines. For each physical line, build
        # a RenderColumn per original column. If a column has no text
        # on this line (because it was shorter), use an empty string;
        # this keeps the row rectangular.
        render_lines = []

        for line_index in range(line_count):

            render_columns = []

            for column_index, column in enumerate(columns):

                allocated_width = column_widths[
                    column_index
                ]

                column_lines = wrapped_columns[
                    column_index
                ]

                # If this column has text on this line, use it.
                # Otherwise, use an empty string to pad the row.
                if line_index < len(column_lines):

                    text = column_lines[line_index]

                else:

                    text = ""

                render_columns.append(
                    RenderColumn(
                        text=text,
                        width=allocated_width,
                        alignment=column.alignment
                    )
                )

            render_lines.append(
                RenderLine(
                    columns=render_columns
                )
            )

        # 5. Return the completed operation
        return ColumnsOperation(
            lines=render_lines
        )


    # --------------------------------------------------
    # COLUMN WIDTH ALLOCATION
    # --------------------------------------------------

    def _calculate_column_widths(
        self,
        columns,
        total_width: int
    ) -> List[int]:
        """
        Convert width_percent values into integer character counts that
        add up to exactly `total_width`.

        Uses the "largest remainder" method, the same one used for
        allocating seats in proportional representation. Each column
        first gets its floor of the exact fractional width; then the
        leftover columns (there are always some, because each floor
        lost less than 1) go to the columns with the largest fractional
        remainders.

        NOTE ON WHY WE NEED A FRACTIONAL ALGORITHM
            A naive implementation ("each column gets round(pct * width)")
            would not add up to `total_width` exactly, leaving gaps at
            the right edge of every row. Another naive implementation
            ("the last column gets whatever is left") would bias the
            last column, sometimes making it visibly too wide or too
            narrow. Largest remainder is the standard solution: it
            distributes the fractional parts as fairly as possible and
            guarantees the total equals `total_width`.
        """

        percentages = [
            column.width_percent
            for column in columns
        ]

        if any(
            percentage <= 0
            for percentage in percentages
        ):
            raise LayoutError(
                "Column widths must be greater than zero"
            )

        percentage_total = sum(percentages)

        if percentage_total <= 0:
            raise LayoutError(
                "Invalid total column width"
            )

        # Normalize percentages if they don't total 100. This is what
        # allows a user to write [1, 1] and get 50/50, or [2, 3] and
        # get 40/60. The absolute values don't matter; only the ratio.
        normalized_percentages = [
            percentage / percentage_total
            for percentage in percentages
        ]

        # Calculate exact fractional widths. For 70/30 on 48 columns,
        # this is [33.6, 14.4].
        exact_widths = [
            percentage * total_width
            for percentage in normalized_percentages
        ]

        # Initially assign floor values. For the example above, this
        # gives [33, 14], losing 0.6 + 0.4 = 1.0 columns total.
        allocated_widths = [
            floor(value)
            for value in exact_widths
        ]

        # Calculate remaining columns. There is always at least one,
        # because each floor loses < 1 and there is at least one column.
        remaining_width = (
            total_width
            - sum(allocated_widths)
        )

        # Each floor() loses less than one column, so the total loss is
        # smaller than the number of columns. If this ever fails, the
        # rounding strategy above has changed and needs another look.
        assert 0 <= remaining_width < len(allocated_widths)

        # Compute each column's "how much did we lose to floor?", as a
        # value in [0, 1). Columns with the biggest loss are the ones
        # that "deserve" the extra character.
        remainders = [
            exact_width - allocated_width
            for exact_width, allocated_width
            in zip(
                exact_widths,
                allocated_widths
            )
        ]

        # Sort column indexes by remainder, descending. The order of the
        # first `remaining_width` entries is exactly the order in which
        # they should receive the leftover characters.
        indexes = sorted(
            range(len(remainders)),
            key=lambda index: remainders[index],
            reverse=True
        )

        # Distribute the leftover columns. For the 70/30 example,
        # remaining_width is 1, so the first index in `indexes` (which
        # is column 0, because 0.6 > 0.4) gets +1, becoming [34, 14].
        for index in indexes[:remaining_width]:

            allocated_widths[index] += 1

        # Prevent columns from receiving zero width. This can happen on
        # very narrow printers: a 1% column on a 2-column printer would
        # get 0 columns, which would make its text unprintable. Better
        # to fail with a clear message than silently produce a broken
        # row.
        if any(
            allocated_width <= 0
            for allocated_width in allocated_widths
        ):
            raise LayoutError(
                "A column received zero character width. "
                "Increase printer width or reduce column count."
            )

        return allocated_widths


    # --------------------------------------------------
    # SEPARATOR LAYOUT
    # --------------------------------------------------

    def _layout_separator(
        self,
        node: SeparatorNode,
        width: int
    ) -> SeparatorOperation:
        """
        Convert a SeparatorNode into a SeparatorOperation.

        The separator is always as wide as the usable line width: a
        separator that doesn't span the full width looks wrong.
        """

        # The user-facing pattern names map to one visible character
        # each. If you add a new pattern to the IR, add its character
        # here. The ".get(..., None)" pattern makes the error branch
        # below catch unknown patterns without a separate try/except.
        pattern_characters = {
            "solid": "-",
            "dashed": "=",
            "dotted": ".",
        }

        character = pattern_characters.get(
            node.pattern
        )

        if character is None:
            raise LayoutError(
                f"Unsupported separator pattern: "
                f"{node.pattern}"
            )

        return SeparatorOperation(
            character=character,
            repeat=width
        )


    # --------------------------------------------------
    # QR LAYOUT
    # --------------------------------------------------

    def _layout_qr(
        self,
        node: QRNode
    ) -> QROperation:
        """
        Convert a QRNode into a QROperation.

        The QR code is always centered. The layout engine does not
        decide how the printer draws the QR (native command vs. raster);
        that is the CapabilityResolver's job. This method produces an
        operation with method=None, meaning "unresolved", which the
        resolver will fill in.
        """

        if not node.value:
            raise LayoutError(
                "QR code data cannot be empty"
            )

        if node.size <= 0:
            raise LayoutError(
                "QR code size must be greater than zero"
            )

        return QROperation(
            data=node.value,

            # Layout does not decide how the printer implements QR.
            # CapabilityResolver chooses the method later. Passing None
            # here is the whole reason the resolver exists.
            method=None,

            size=node.size,

            # QR codes are conventionally centered; hardcoded here
            # because the IR does not expose it (and shouldn't: it's a
            # presentational choice, not a user choice).
            alignment="center"
        )


    # --------------------------------------------------
    # FEED LAYOUT
    # --------------------------------------------------

    def _layout_feed(
        self,
        node: FeedNode
    ) -> FeedOperation:
        """
        Convert a FeedNode into a FeedOperation.

        The only transformation is the negative check. Everything else
        passes through. (The 255-line maximum is enforced by the backend,
        not here, because it is a printer protocol limit, not a data
        validity limit.)
        """

        if node.lines < 0:
            raise LayoutError(
                "Feed lines cannot be negative"
            )

        return FeedOperation(
            lines=node.lines
        )


    # --------------------------------------------------
    # CUT LAYOUT
    # --------------------------------------------------

    def _layout_cut(
        self,
        node: CutNode
    ) -> CutOperation:
        """
        Convert a CutNode into a CutOperation.

        No transformation at all. The mode ("full" or "partial") is
        validated by validate_receipt and passed through unchanged.
        """

        return CutOperation(
            mode=node.mode
        )


    # --------------------------------------------------
    # TEXT WRAPPING
    # --------------------------------------------------

    def _wrap_text(
        self,
        text: str,
        width: int
    ) -> List[str]:
        """
        Wrap `text` onto lines of at most `width` characters.

        Rules:
          * Explicit "\\n" characters start a new line.
          * Blank lines (from consecutive "\\n") are preserved.
          * Whitespace between words is collapsed to a single space.
          * Words longer than `width` are split into hard chunks of
            exactly `width` characters.
          * A word that would overflow the current line starts a new
            line; a word that fits is appended with one space.

        The result is never empty: a blank input produces [""].

        NOTE ON THE WHITESPACE COLLAPSE
            `paragraph.split()` with no argument splits on any run of
            whitespace and drops the empty strings. That means a text
            like "  hello   world  " becomes ["hello", "world"], which
            then rejoins as "hello world". For receipts this is
            desirable: leading and trailing spaces are almost always
            accidental, and a user who wants indentation can write
            spaces inside a single word (e.g. "    Item"). The
            alternative (preserving all whitespace exactly) would make
            column alignment fragile, because trailing spaces would
            affect the width of a cell.
        """

        if width <= 0:
            raise LayoutError(
                "Text wrapping width must be greater than zero"
            )

        # An empty string produces one empty line, not zero lines. This
        # matters because TextNode("") should still produce one
        # TextOperation (a blank line), not be silently skipped.
        if text == "":
            return [""]

        result = []

        # Handle explicit newline characters. Each "paragraph" is what
        # was between two "\\n"s; consecutive newlines produce empty
        # paragraphs, which become blank lines in the output.
        paragraphs = text.split("\n")

        for paragraph in paragraphs:

            # Preserve blank lines. If a user wrote "a\n\nb", the middle
            # empty paragraph should become a blank line in the output.
            if paragraph == "":
                result.append("")
                continue

            # Whitespace between words is collapsed to a single space
            # (paragraph.split() with no argument). See NOTE ON THE
            # WHITESPACE COLLAPSE above.
            words = paragraph.split()

            current_line = ""

            for word in words:

                # Handle words longer than the width. A single word that
                # does not fit must be broken, even if that means
                # splitting a URL or a long identifier across lines. The
                # alternative (letting it overflow) would break column
                # alignment for every subsequent row.
                if len(word) > width:

                    # Flush current line first. Otherwise the oversized
                    # word would start on a line that already has
                    # content, causing the row to exceed the width.
                    if current_line:

                        result.append(current_line)
                        current_line = ""

                    # Split the long word into chunks of exactly
                    # `width` characters. The last chunk may be shorter.
                    chunks = [
                        word[index:index + width]
                        for index in range(
                            0,
                            len(word),
                            width
                        )
                    ]

                    # Keep the final chunk for possible combination
                    # with the next word. If the next word would fit on
                    # the same line, combining them saves a line; if
                    # not, the final chunk will be flushed when the
                    # next word starts a new line.
                    result.extend(chunks[:-1])

                    current_line = chunks[-1]

                    continue

                # Try to add the word to current line. If there is
                # already content, we need a space between the previous
                # word and this one; otherwise this word starts the
                # line.
                if current_line:

                    candidate = (
                        current_line
                        + " "
                        + word
                    )

                else:

                    candidate = word

                # If candidate fits, continue line. Otherwise, finish
                # the previous line and start a new one with this word.
                if len(candidate) <= width:

                    current_line = candidate

                else:

                    result.append(current_line)

                    current_line = word

            # Add final line of paragraph. If the paragraph ended with
            # a word that was just added to current_line, it needs to
            # be flushed. If the paragraph was all whitespace, we
            # already handled it above.
            if current_line:

                result.append(current_line)

        return result