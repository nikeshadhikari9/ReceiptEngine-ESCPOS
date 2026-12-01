"""
render_plan.py - the printer-aware "to do" list for the backend.

WHAT IS THIS FILE FOR?
    ReceiptIR says "a table row with two columns". RenderPlan says
    "column A is exactly 34 characters, column B is exactly 14
    characters, and this is the 3-line result after wrapping". RenderPlan
    is what the backend reads.

    Same content, different precision. ReceiptIR is *intent*;
    RenderPlan is *measurements*. The layout engine is the bridge.

    This file has no algorithms. Every operation is a plain data holder:
    a dataclass with fields, no methods. If you're looking for the logic,
    it's in layout_engine.py.

WHERE DOES IT FIT?
    ReceiptIR      (ir/receipt.py)                "what to print"
        -> LayoutEngine                           "how it fits on paper"
        -> RenderPlan  (this file)               <- you are here
        -> CapabilityResolver                     "which method to use"
        -> ESCPosBackend                          "the actual bytes"
        -> Transport                              "the wire"

    RenderPlan is the *only* thing the resolver and the backend agree
    on. They don't see ReceiptIR, and the IR doesn't see them.

HOW DO I USE IT?
    You almost never construct a RenderPlan yourself. The layout engine
    produces one. If you want to feed the backend a hand-built plan
    (for tests, or for a custom pipeline)::

        from compiler.render_plan import (
            RenderPlan, TextOperation, RenderStyle,
        )

        plan = RenderPlan(
            printer_id="printer_001",
            operations=[
                TextOperation(
                    text="HELLO",
                    style=RenderStyle(alignment="center", bold=True),
                ),
            ],
        )
        backend.render(plan, printer_profile)

IMPORTANT: THE PLAN MUST BE RESOLVED BEFORE REACHING THE BACKEND.
    Some operations (QROperation) carry a `method` field that is None by
    default. The CapabilityResolver fills it in. If the backend sees a
    QROperation with method=None, it raises ESCPosError telling you the
    plan wasn't resolved. That check is in the backend, not here.

IMPORTANT: THE SAME OPERATIONS CAN PRINT DIFFERENTLY ON DIFFERENT
PRINTERS.
    This is the *point* of separating ReceiptIR from RenderPlan. An
    operation like ColumnsOperation(lines=[...]) carries pre-computed
    character widths. Those widths were chosen by the layout engine for
    one specific printer. If you pass this RenderPlan to a different
    printer, you'll get the wrong widths. RenderPlan is single-use:
    build it for a printer, hand it to that printer.

NOTE ON WHY THIS FILE EXISTS SEPARATELY FROM ir/receipt.py
    Because the two objects answer different questions:

      ReceiptIR         - "does the user want a table?" (printer-agnostic)
      RenderPlan        - "exactly how many characters per column on
                           this 80 mm printer?" (printer-specific)

    If they were one class, every printer-specific decision would have
    to live somewhere else (probably as a mutable field on the receipt
    object), and the same receipt could not be printed on two printers
    without conflict. Keeping them separate means the resolver and
    backend never need to know what paper is loaded; that is decided
    once, in the layout engine.
"""

# Same imports as ir/receipt.py, and for the same reason: this file
# declares data classes. "field" is needed for default_factory so that
# list-typed attributes get a fresh list per instance, not a shared one.
from dataclasses import dataclass, field

# Type hints only. See ir/receipt.py for the explanation of each.
from typing import List, Literal, Union, Optional


# --------------------------------------------------
# 1. TEXT STYLE
# --------------------------------------------------

@dataclass
class RenderStyle:
    """
    How a piece of text looks, ready for the backend.

    This is a *parallel* of ir.receipt.TextStyle. The two look identical
    today, but they exist for different reasons:

      * ir.TextStyle is what the *application* says. It is user-facing:
        "I want this centered and bold".
      * RenderStyle is what the *layout engine* has decided to apply.
        It is printer-facing: "the printer should be told to center,
        bold, and use normal size".

    They are kept separate so that a future change to one does not have
    to ripple through the other. For example, if TextStyle gains an
    "italic" option that the printer protocol cannot do, RenderStyle
    would just not have that field, and the layout engine would drop it
    (or raise an error) during conversion.
    """

    alignment: Literal["left", "center", "right"] = "left"
    bold: bool = False
    size: Literal["normal", "large", "double"] = "normal"


# --------------------------------------------------
# 2. BASE RENDER OPERATION
# --------------------------------------------------

@dataclass
class RenderOperation:
    """
    The parent of every operation in a RenderPlan.

    Like ReceiptNode in ir/receipt.py, this class exists only to give the
    operations a common parent type. You never create one directly; you
    create a TextOperation, a ColumnsOperation, and so on, each of which
    inherits from this class.

    Why bother with a common parent? Because it lets RenderPlan.operations
    have a meaningful element type (see RenderOperationType below), and
    because the backend's isinstance-dispatch checks could one day be
    replaced by "does this object have a render() method" duck-typing if
    you ever wanted to make operations polymorphic.
    """

    pass


# --------------------------------------------------
# 3. TEXT OPERATION
# --------------------------------------------------

@dataclass
class TextOperation(RenderOperation):
    """
    One physical line of text.

    A single TextNode can produce many TextOperations (one per wrapped
    line). So "one TextOperation" means "one line of output", not "one
    piece of user text". This is the level at which the backend operates:
    a line of text, with a specific style, followed by a line feed.

    Attributes:
        text: the exact characters to print on this line. Already
            wrapped; no newline at the end (the backend adds the LF).
        style: how the line should be printed.
    """

    text: str
    style: RenderStyle = field(default_factory=RenderStyle)


# --------------------------------------------------
# 4. COLUMN LINE
# --------------------------------------------------

@dataclass
class RenderColumn:
    """
    One cell of a table row, ready for the backend.

    Unlike ir.ReceiptColumn, `width` here is an exact character count,
    not a percentage. It was computed by the layout engine for a specific
    printer.

    Attributes:
        text: the cell's contents on this line. It has been wrapped and
            is guaranteed to fit within `width`. It may be empty (when a
            shorter column has run out of text and the row continues
            because a different column has more).
        width: the exact number of character cells this column occupies.
        alignment: how the text is padded within `width`: "left" pads on
            the right, "right" pads on the left, "center" pads both sides.
    """

    text: str
    width: int
    alignment: Literal["left", "center", "right"] = "left"


@dataclass
class RenderLine:
    """
    One physical row of a table.

    A ColumnsOperation contains a list of these. The number of lines in
    the operation is the number of physical rows: for a two-column row
    where the left cell wraps to 3 lines and the right cell is short,
    there will be 3 RenderLines, and the right cell will be empty on
    lines 2 and 3.

    Attributes:
        columns: the cells of this row, in left-to-right order. Every
            RenderLine in one operation has the same number of columns,
            because they all came from the same source row.
    """

    columns: List[RenderColumn] = field(default_factory=list)


# --------------------------------------------------
# 5. COLUMNS OPERATION
# --------------------------------------------------

@dataclass
class ColumnsOperation(RenderOperation):
    """
    A table row, possibly wrapped onto multiple physical lines.

    Unlike a TextNode, a ColumnsNode produces exactly ONE operation
    regardless of how many lines it wraps to. The operation contains all
    the physical lines. This keeps the concept "this was one table row"
    visible to the backend, which is useful if the backend ever wants to
    add row separators or keep the row together across page breaks.

    Attributes:
        lines: the physical lines of the row, top to bottom.
    """

    lines: List[RenderLine] = field(default_factory=list)


# --------------------------------------------------
# 6. SEPARATOR OPERATION
# --------------------------------------------------

@dataclass
class SeparatorOperation(RenderOperation):
    """
    A horizontal rule drawn with a repeated character.

    Unlike a SeparatorNode, the character is already chosen (from the
    pattern name) and the repeat count is already computed (from the
    printer width). The backend just emits `repeat` copies of
    `character`, then a line feed.

    Attributes:
        character: the single character to repeat. Default "-" is a
            sensible fallback for a hand-built plan; the layout engine
            always overwrites it.
        repeat: how many times to repeat. Default 48 matches the width
            of an 80 mm printer, so a hand-built plan is printable
            without specifying it. The layout engine always overwrites
            it with the actual usable width.
    """

    character: str = "-"
    repeat: int = 48


# --------------------------------------------------
# 7. QR OPERATION
# --------------------------------------------------

@dataclass
class QROperation(RenderOperation):
    """
    A QR code, with the method either undecided or decided.

    This is the only operation whose `method` field is Optional. Before
    the CapabilityResolver runs, `method` is None (the layout engine
    leaves it that way). After the resolver runs, `method` is one of
    "native" or "raster", chosen from what the printer and backend
    jointly support.

    Attributes:
        data: the payload. Encoded as UTF-8 by the backend, regardless of
            the printer's code page configuration (QR scanners expect
            UTF-8, not the printer's display code page).
        method: how the QR is produced, or None if unresolved.
        size: how big each module of the QR is, in printer dots.
        alignment: where the QR sits on the line.
    """

    data: str

    # NOTE ON THE method=None SENTINEL
    #   This field is Optional because the layout engine deliberately
    #   does not decide it. It is the resolver's job: "given this
    #   printer and this backend, can we do native or raster?". The
    #   layout engine has neither piece of information, so it writes
    #   None and moves on. Passing a QROperation with method=None to the
    #   backend is an error, caught by the backend with a clear message.
    #
    #   Every other operation in this file has non-Optional fields,
    #   because there is nothing left to decide for them. QR is special
    #   because it is the one operation whose implementation method
    #   depends on the printer+backend combination, not on the printer
    #   alone.
    method: Optional[Literal["native", "raster"]] = None

    size: int = 6
    alignment: Literal["left", "center", "right"] = "center"


# --------------------------------------------------
# 8. FEED OPERATION
# --------------------------------------------------

@dataclass
class FeedOperation(RenderOperation):
    """
    Push paper forward by N lines.

    Attributes:
        lines: how many blank lines to feed. The backend enforces the
            protocol limit (0-255); the layout engine already checked
            that `lines` is not negative.
    """

    lines: int = 1


# --------------------------------------------------
# 9. CUT OPERATION
# --------------------------------------------------

@dataclass
class CutOperation(RenderOperation):
    """
    Cut the paper.

    Attributes:
        mode: "full" cuts through, "partial" leaves a small tab. The
            difference is one byte at the protocol level, but the
            physical result is different enough to be worth exposing.
    """

    mode: Literal["full", "partial"] = "full"


# --------------------------------------------------
# 10. RENDER PLAN
# --------------------------------------------------

# A short name for "any of the operation types above". Used by
# RenderPlan below to say what goes in .operations. It is a complete
# list: if you add a new operation class, add it here too.
RenderOperationType = Union[
    TextOperation,
    ColumnsOperation,
    SeparatorOperation,
    QROperation,
    FeedOperation,
    CutOperation
]


@dataclass
class RenderPlan:
    """
    A complete, printer-specific "to do" list for the backend.

    This is the object the backend consumes. It carries the operations
    in order plus a list of warnings that accumulated during resolution.
    A caller who wants to know "did anything fall back?" reads
    `.warnings`.

    Attributes:
        printer_id: which printer this plan is for. Used to catch the
            mistake of printing one printer's plan on another. The
            ReceiptPrinter checks this against its own profile.
        operations: the ordered list of things the backend should emit.
            Order is preserved from the IR.
        warnings: any messages that accumulated during resolution, e.g.
            "QR code will be printed using raster fallback." Empty if
            nothing noteworthy happened.
    """

    printer_id: str

    # As in every other list field in this codebase, default_factory
    # gives each instance its own list. A plain "= []" would share one
    # list across every RenderPlan ever created.
    operations: List[RenderOperationType] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)