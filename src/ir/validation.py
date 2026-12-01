"""
validation.py - reject malformed receipt data before any work is done.

WHAT IS THIS FILE FOR?
    ReceiptIR lets you build any receipt you want, right or wrong. This
    file answers one question for each receipt before anything else
    happens: "is this data even valid?"

    "Valid" here means *well-formed*: text fields are strings, sizes are
    whole numbers within the range the engine supports, alignment
    values are one of the allowed names, and so on. It says nothing
    about whether the receipt fits on a printer, whether the QR code is
    too big for the paper, or whether the printer supports a cutter.
    Those questions need a printer profile and belong to the layout
    engine and the capability resolver.

WHERE DOES IT FIT?
    ReceiptIR      (ir/receipt.py)
        -> validate_receipt()  (this file)         <- you are here
        -> LayoutEngine      (compiler/layout_engine.py)
        -> RenderPlan
        -> CapabilityResolver
        -> ESCPosBackend
        -> Transport

    The layout engine calls validate_receipt() as its very first line,
    so no invalid data can reach any later stage. If you write your own
    pipeline, call it yourself first; the layout engine will not help if
    you skip it.

HOW DO I USE IT?
    You rarely call it yourself. Just build your receipt and hand it to
    ReceiptPrinter; the check runs automatically::

        printer.print_receipt(receipt)   # validates, lays out, prints

    If you are writing tests, or a tool that builds receipts and wants
    to fail early with a clean error, call it directly::

        from ir.validation import validate_receipt

        validate_receipt(receipt)   # raises InvalidReceiptError if bad

    The function returns None on success. That is the pattern: "raise on
    bad, return normally on good". Callers can write::

        validate_receipt(receipt)
        layout = engine.layout(receipt, profile)

    without a conditional.

IMPORTANT: THIS FILE KNOWS NOTHING ABOUT PRINTERS.
    There is no "does it fit in 48 columns?" check here, no "does this
    printer support QR?" check, no "can this printer cut?" check. Those
    are the layout engine's and the capability resolver's jobs. Mixing
    them in would tie receipt validation to one printer, and the same
    receipt should be valid for *every* printer.

IMPORTANT: TEXT IS A SECURITY BOUNDARY.
    Customer-supplied text can contain bytes that a thermal printer
    interprets as commands — ESC p opens the cash drawer, for example.
    Receipts frequently contain text from untrusted sources (product
    names from a CSV, customer notes). The `_check_printable_text`
    function below is the boundary where those bytes are rejected.
    Never remove it, and never relax it to allow control characters
    other than "\\n". See NOTE ON PRINTER COMMAND INJECTION below.
"""

from math import isfinite

from errors import InvalidReceiptError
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

# The complete set of accepted values for each closed-choice field.
# These live here, not in ir/receipt.py, because validation is the only
# thing that reads them. The node classes declare the *type* (Literal)
# which a type checker enforces; this module enforces it at runtime.
ALIGNMENTS = ("left", "center", "right")
TEXT_SIZES = ("normal", "large", "double")
SEPARATOR_PATTERNS = ("solid", "dashed", "dotted")
CUT_MODES = ("full", "partial")


# --------------------------------------------------
# 1. PUBLIC ENTRY POINT
# --------------------------------------------------

def validate_receipt(receipt) -> None:
    """
    Raise InvalidReceiptError if the receipt is not valid; return None
    if it is.

    A receipt is a ReceiptIR whose .nodes list is a list of recognized
    node objects, each of which is valid according to its own rules.

    Args:
        receipt: the object to validate. Usually a ReceiptIR, but the
            function accepts any object so that it can produce a clear
            error message when the caller passes the wrong type.

    Raises:
        InvalidReceiptError: if the receipt is not a ReceiptIR, its
            .nodes is not a list, or any node fails its own check.
            The message names the exact node index and type, e.g.
            ``nodes[2] (TextNode): value must be a string, got int.``
    """

    # Check the outermost shape first. A caller who does
    # validate_receipt("hello") should get a clean error, not an
    # AttributeError from trying to read .nodes on a string.
    if not isinstance(receipt, ReceiptIR):
        raise InvalidReceiptError(
            f"Expected a ReceiptIR, got {type(receipt).__name__}."
        )

    # .nodes must be a list. An empty list is valid (an empty receipt
    # prints nothing, which is fine).
    if not isinstance(receipt.nodes, list):
        raise InvalidReceiptError(
            f"ReceiptIR.nodes must be a list, "
            f"got {type(receipt.nodes).__name__}."
        )

    # Validate each node in order. Fails on the first bad one: the
    # caller fixes one error, reruns, gets the next. This is the
    # standard pattern for validator functions because a user fixing
    # one thing at a time is easier than reading a list of twenty.
    for index, node in enumerate(receipt.nodes):
        _validate_node(index, node)


# --------------------------------------------------
# 2. SHARED HELPERS
# --------------------------------------------------

# NOTE ON THE "_" PREFIX
#   Functions whose names start with an underscore (_fail, _is_int,
#   _validate_node, ...) are "private" by convention: other files
#   should not call them. Python does not enforce that; it is a message
#   to the reader that the function is an implementation detail and may
#   change without warning. The only public name in this file is
#   validate_receipt.

def _fail(index, node, message):
    """
    Raise InvalidReceiptError with a consistent, informative message.

    Every failure goes through this function, so every error message
    has the same shape: ``nodes[<index>] (<Type>): <message>``. When
    the format changes, only this function changes.
    """
    raise InvalidReceiptError(
        f"nodes[{index}] ({type(node).__name__}): {message}"
    )


def _is_int(value) -> bool:
    """
    True if value is an int and NOT a bool.

    Python treats bool as a kind of int (True == 1, False == 0). Without
    the explicit bool exclusion, FeedNode(lines=True) would pass an
    "integer" check and silently mean 1. That is almost never what a
    caller intends; rejecting it is more useful than accepting it.
    """
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    """
    True if value is an int or float, is not a bool, and is finite
    (not NaN, not +/- infinity).

    Used for column width_percent. A NaN width would poison every
    downstream arithmetic operation silently. A bool would be
    misinterpreted as 0 or 1. Infinity has no meaningful interpretation
    as a percentage of a finite line.
    """
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
    )


def _check_printable_text(index, node, label, value):
    """
    Verify that `value` is a string without unsafe control characters.

    `label` is a short description of the field, used in error messages
    (e.g. "value" or "columns[2].value"). The label is how a caller with
    a deeply nested ColumnsNode can tell *which* cell was bad.

    See NOTE ON PRINTER COMMAND INJECTION below for why control
    characters are rejected.
    """

    if not isinstance(value, str):
        _fail(
            index, node,
            f"{label} must be a string, got {type(value).__name__}."
        )

    # \n is the ONLY allowed control character. Everything else in
    # 0x00-0x1F plus 0x7F (DEL) is rejected, because a thermal printer
    # interprets bytes in that range as commands, not text.
    #
    # NOTE ON PRINTER COMMAND INJECTION
    #   ESC/POS (the most common thermal printer protocol) uses bytes
    #   below 0x20 to introduce commands. The exact command list
    #   depends on the printer, but the well-known ones include:
    #
    #     ESC p       (0x1B 0x70)  open the cash drawer
    #     ESC @       (0x1B 0x40)  reset the printer
    #     ESC a n     (0x1B 0x61)  change alignment
    #     GS ( k      (0x1D 0x28)  print a QR code, change QR settings
    #     GS V m      (0x1D 0x56)  cut the paper
    #     LF          (0x0A)       line feed (deliberately allowed here)
    #
    #   If a receipt includes raw ESC bytes from customer data (a
    #   product name typed by a user, a note pulled from a database,
    #   text from a CSV import), and those bytes reach the printer, the
    #   printer will obey them. A malicious product name could reset
    #   the printer, open the cash drawer, or print its own receipt.
    #
    #   This check is the boundary. It rejects those bytes here, so no
    #   downstream stage ever has to worry about them.
    for character in value:
        code = ord(character)

        # "\n" is allowed: the layout engine turns it into a new line.
        # Other control characters (ESC, GS, NUL, tab...) would be sent
        # to the printer as raw bytes and could act as printer commands.
        if character != "\n" and (code < 0x20 or code == 0x7F):
            _fail(
                index, node,
                f"{label} contains a control character "
                f"(code {code}), which is not allowed."
            )


def _check_choice(index, node, label, value, allowed):
    """
    Verify that `value` is one of the values in `allowed`.

    Used for every "one of these strings" field. The error message
    lists all the valid values, so the reader does not have to open
    another file to know what to type instead.
    """
    if value not in allowed:
        _fail(
            index, node,
            f"{label} must be one of {list(allowed)}, got {value!r}."
        )


# --------------------------------------------------
# 3. NODE-BY-NODE CHECKS
# --------------------------------------------------

def _validate_node(index, node):
    """
    Validate one node from ReceiptIR.nodes.

    `index` is the node's position in the list, used only for error
    messages. `node` is the node itself; the function dispatches on its
    type, so each node class gets its own set of checks.

    `section` is an attribute every ReceiptNode subclass inherits from
    ReceiptNode. It's checked once here, not repeated in every branch.
    """

    # `section` is present on every ReceiptNode subclass, so this check
    # runs before the type dispatch. A node with section=5 fails here,
    # regardless of what kind of node it is. Using getattr with a
    # default means a future non-ReceiptNode subclass added to the
    # union still gets a clear error rather than an AttributeError.
    section = getattr(node, "section", None)

    if section is not None and not isinstance(section, str):
        _fail(index, node, "section must be a string or None.")

    if isinstance(node, TextNode):
        _check_printable_text(index, node, "value", node.value)

        style = node.style

        if not isinstance(style, TextStyle):
            _fail(index, node, "style must be a TextStyle.")

        _check_choice(index, node, "alignment", style.alignment, ALIGNMENTS)
        _check_choice(index, node, "size", style.size, TEXT_SIZES)

        if not isinstance(style.bold, bool):
            _fail(index, node, "bold must be True or False.")

    elif isinstance(node, ColumnsNode):
        # A row with no columns is meaningless and would crash later
        # code that does max(...) on an empty sequence. Catch it here.
        if not isinstance(node.columns, list) or not node.columns:
            _fail(index, node, "columns must be a non-empty list.")

        for column_number, column in enumerate(node.columns):
            # `label` is the fully-qualified path to this column,
            # e.g. "columns[2]". Used in error messages so a reader
            # can find the exact cell that failed, even in a wide row.
            label = f"columns[{column_number}]"

            if not isinstance(column, ReceiptColumn):
                _fail(index, node, f"{label} must be a ReceiptColumn.")

            _check_printable_text(
                index, node, f"{label}.value", column.value
            )

            # width_percent must be a finite number > 0. NaN, inf, 0,
            # and negative values are all rejected. A column with
            # width_percent=0 would produce zero character width,
            # which the layout engine would then reject with a less
            # clear message.
            if not _is_number(column.width_percent) or column.width_percent <= 0:
                _fail(
                    index, node,
                    f"{label}.width_percent must be a number "
                    f"greater than 0, got {column.width_percent!r}."
                )

            _check_choice(
                index, node, f"{label}.alignment",
                column.alignment, ALIGNMENTS
            )

    elif isinstance(node, SeparatorNode):
        _check_choice(
            index, node, "pattern", node.pattern, SEPARATOR_PATTERNS
        )

    elif isinstance(node, QRNode):
        # The QR payload must be a non-empty string. The backend will
        # encode it as UTF-8, so any Unicode is allowed; the length
        # limit (65532 bytes) is enforced later because it depends on
        # UTF-8 encoding, not on Python character count.
        if not isinstance(node.value, str) or node.value == "":
            _fail(index, node, "value must be a non-empty string.")

        # NOTE ON WHY MAX BOUNDS LIVE HERE
        #   The QR module size is 1-16 at the *protocol* level (both
        #   ESC/POS and most thermal printers that accept QR commands
        #   honor that range). "16" is not a printer-specific number;
        #   it is a protocol constant. Putting the check here means a
        #   user gets InvalidReceiptError immediately, instead of
        #   getting an ESCPosError from deep inside the backend after
        #   layout, resolution and encoding have all succeeded.
        #
        #   If a future backend ever supported a different range
        #   (some printer vendors extend the range to 1-32), the
        #   backend would be the place to widen the check, and this
        #   function would stay as-is (rejecting 0 and >255, the safe
        #   cross-protocol bounds).
        if not _is_int(node.size) or not (1 <= node.size <= 16):
            _fail(
                index, node,
                f"size must be a whole number between 1 and 16, "
                f"got {node.size!r}."
            )

    elif isinstance(node, FeedNode):
        # Same reasoning as QR size above: 255 is a protocol-level
        # limit (the feed command takes a single byte), not a
        # printer-specific one. Check it here so the user finds out
        # before anything else runs.
        if not _is_int(node.lines) or not (0 <= node.lines <= 255):
            _fail(
                index, node,
                f"lines must be a whole number between 0 and 255, "
                f"got {node.lines!r}."
            )

    elif isinstance(node, CutNode):
        _check_choice(index, node, "mode", node.mode, CUT_MODES)

    else:
        # validate_receipt was called with a ReceiptIR whose .nodes
        # list contains an object that is not one of the known node
        # types. That can happen if a caller used a custom node class,
        # or if the union in ir/receipt.py was extended without
        # updating this function. Either way, the error is clear.
        _fail(index, node, "unsupported receipt node type.")