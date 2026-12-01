"""
receipt.py - the printer-independent description of a receipt ("ReceiptIR").

WHAT IS THIS FILE FOR?
    This is where your application describes WHAT it wants on a receipt:
    some text, a table row, a line, a QR code, some blank space, a cut.
    It says nothing about HOW or WHERE it will be printed.

    There are no printer commands in here, and no paper widths. That is on
    purpose. Because of it, the very same receipt can be printed on an
    80 mm printer, a 58 mm printer, or a printer from another maker, and
    only the later stages of the pipeline change.

WHERE DOES IT FIT?
    ReceiptIR  (this file)       what the application wants to print
        -> LayoutEngine          works out line breaks and column widths
        -> RenderPlan            how it will be laid out
        -> CapabilityResolver    checks what the printer can really do
        -> ESCPosBackend         turns the plan into printer bytes
        -> Transport             sends the bytes to the printer

    "IR" means "Intermediate Representation": a middle format that sits
    between the application and the printer.

HOW DO I USE IT?
    A receipt is a list of "nodes". Each node is one piece of the receipt,
    and they are printed from the first to the last::

        from ir.receipt import (
            ReceiptIR, TextNode, TextStyle, ColumnsNode, ReceiptColumn,
            SeparatorNode, FeedNode, CutNode,
        )

        receipt = ReceiptIR(nodes=[
            TextNode(
                value="MY SHOP",
                style=TextStyle(alignment="center", bold=True),
            ),
            SeparatorNode(),
            ColumnsNode(columns=[
                ReceiptColumn("Momo", width_percent=70),
                ReceiptColumn("Rs. 250", width_percent=30, alignment="right"),
            ]),
            FeedNode(lines=3),
            CutNode(),
        ])

IMPORTANT: THESE CLASSES DO NOT CHECK THEIR OWN VALUES.
    Python will happily let you write TextNode(value=123). The values are
    checked later by validate_receipt() in ir/validation.py, which runs
    automatically at the start of layout. That function gives clear error
    messages such as:
        nodes[2] (TextNode): value must be a string, got int.
"""

# "dataclass" writes boring code for us (see the note on @dataclass below).
# "field" lets us give a dataclass attribute a more careful default value.
from dataclasses import dataclass, field

# These are "type hints". They describe what kind of value an attribute
# should hold. Python does NOT enforce them while the program runs; they
# are documentation for people, editors and tools.
#   Optional[str]        -> a string, or None (meaning "nothing")
#   List[X]              -> a list whose items are all of type X
#   Literal["a", "b"]    -> only these exact values are allowed
#   Union[A, B]          -> either an A or a B
from typing import Optional, List, Literal, Union


# --------------------------------------------------
# 1. TEXT STYLE
# --------------------------------------------------

# NOTE ON @dataclass
#   Writing "@dataclass" above a class tells Python to create the usual
#   __init__ method, a readable printout (repr) and == comparison for us,
#   based on the attributes listed in the class. So this:
#
#       TextStyle(bold=True)
#
#   works without us writing any __init__ code. Attributes written as
#   "name: type = value" become optional arguments with that default.

@dataclass
class TextStyle:
    """
    How a piece of text should look.

    Every attribute has a default, so ``TextStyle()`` means plain text
    on the left side of the paper.

    Attributes:
        alignment: where the text sits on the line: ``"left"``,
            ``"center"`` or ``"right"``.
        bold: ``True`` for bold text.
        size: ``"normal"``, ``"large"`` or ``"double"``. Today "large" and
            "double" both print at twice the normal width and height;
            they are kept as two names for future use.
    """

    alignment: Literal["left", "center", "right"] = "left"
    bold: bool = False
    size: Literal["normal", "large", "double"] = "normal"


# --------------------------------------------------
# 2. BASE RECEIPT NODE
# --------------------------------------------------

@dataclass
class ReceiptNode:
    """
    The parent of every receipt piece.

    You never create a ReceiptNode yourself. It exists so that all the
    pieces (text, columns, separator...) share the attributes defined
    here. A class that is built "on top of" another one is said to
    *inherit* from it, as in ``class TextNode(ReceiptNode)`` below.

    Attributes:
        section: an optional label you can attach to a node for your own
            bookkeeping, for example ``"header"`` or ``"items"``. The
            engine checks that it is text (or None) but never uses it.
    """

    # Free-form label the caller can attach to a node for its own
    # bookkeeping. The engine validates the type but never reads it.
    section: Optional[str] = None


# --------------------------------------------------
# 3. TEXT NODE
# --------------------------------------------------

# NOTE ON DEFAULTS
#   Every node class below gives ALL of its attributes a default value
#   (value: str = "", size: int = 6, ...). That is not a style choice. A
#   dataclass rule says: once the parent class (ReceiptNode) has an
#   attribute with a default (section = None), every attribute added by a
#   child class must also have a default. Python raises an error otherwise.

@dataclass
class TextNode(ReceiptNode):
    """
    A piece of text, printed as one or more lines.

    Long text is wrapped onto several lines automatically by the layout
    engine. A newline character (``\\n``) starts a new line. Other control
    characters are rejected by validation, so customer-supplied text can
    never send commands to the printer.

    Attributes:
        value: the text to print.
        style: how it looks (alignment, bold, size).
    """

    value: str = ""

    # Why "field(default_factory=TextStyle)" and not just "= TextStyle()"?
    # A default written directly would be created ONCE and then SHARED by
    # every TextNode (changing one node's style would change them all).
    # default_factory means "call TextStyle() separately for each new
    # TextNode", so each node gets its own copy. Python forbids the
    # shortcut for this reason.
    style: TextStyle = field(default_factory=TextStyle)


# --------------------------------------------------
# 4. COLUMN NODE
# --------------------------------------------------

@dataclass
class ReceiptColumn:
    """
    One cell of a table row. It is NOT a node by itself: it lives inside
    a ColumnsNode.

    Attributes:
        value: the text in this cell.
        width_percent: how much of the line this cell takes. 70 means 70%.
            The values in one row do not have to add up to 100: the
            layout engine scales them. For example 1 and 1 share the line
            equally.
        alignment: how the text sits inside its cell: ``"left"``,
            ``"center"`` or ``"right"``. Prices usually use ``"right"``.

    Note:
        This is a *percentage*, a wish. The layout engine turns it into a
        real number of characters that depends on the printer (the same
        70% is 34 characters on an 80 mm printer and 22 on a 58 mm one).
        That finished number is stored in ``RenderColumn.width`` in
        render_plan.py.
    """

    value: str
    # percentage of the line; values don't have to add up to 100
    width_percent: float
    alignment: Literal["left", "center", "right"] = "left"


@dataclass
class ColumnsNode(ReceiptNode):
    """
    One table row made of side-by-side columns, such as an item name on
    the left and its price on the right.

    If the text in a cell is too long for its width, it wraps onto extra
    lines, and the other cells in that row stay empty on those lines.

    Attributes:
        columns: the cells of the row, from left to right. There must be
            at least one, and each ``width_percent`` must be greater
            than 0.
    """

    columns: List[ReceiptColumn] = field(default_factory=list)


# --------------------------------------------------
# 5. SEPARATOR NODE
# --------------------------------------------------

@dataclass
class SeparatorNode(ReceiptNode):
    """
    A horizontal line across the full printable width.

    Attributes:
        pattern: which character the line is drawn with. The layout
            engine decides the exact character: ``"solid"`` uses ``-``,
            ``"dashed"`` uses ``=`` and ``"dotted"`` uses ``.``.
    """

    pattern: Literal["solid", "dashed", "dotted"] = "solid"


# --------------------------------------------------
# 6. QR CODE NODE
# --------------------------------------------------

@dataclass
class QRNode(ReceiptNode):
    """
    A QR code, always printed centered.

    Attributes:
        value: the data stored in the QR code, for example a web address.
            It must not be empty. It is encoded as UTF-8, which is what
            phone scanners expect.
        size: how big each tiny square of the code is, in printer dots.
            A bigger number gives a bigger code. Validation requires at
            least 1; the ESC/POS backend additionally requires 16 or
            less, because that is the limit of the ESC/POS command.
    """

    value: str = ""
    size: int = 6


# --------------------------------------------------
# 7. FEED NODE
# --------------------------------------------------

@dataclass
class FeedNode(ReceiptNode):
    """
    Blank space: push the paper forward.

    Before a CutNode it is common to feed a few lines, so the last line
    of text moves past the cutter and is not sliced through.

    Attributes:
        lines: how many empty lines to feed. Validation requires 0 or
            more; the ESC/POS backend additionally limits it to 255.
    """

    lines: int = 1


# --------------------------------------------------
# 8. CUT NODE
# --------------------------------------------------

@dataclass
class CutNode(ReceiptNode):
    """
    Cut the paper. Normally the last item of a receipt.

    A printer without a cutter makes the pipeline stop with a
    CapabilityError before anything is printed.

    Attributes:
        mode: ``"full"`` cuts all the way through. ``"partial"`` leaves a
            small piece uncut so the receipt stays attached.
    """

    mode: Literal["full", "partial"] = "full"


# --------------------------------------------------
# 9. RECEIPT IR
# --------------------------------------------------

# A "type alias": a short name for "any one of these node types". It is
# used below to say what kind of things go in ReceiptIR.nodes.
# Note that ColumnsNode, TextNode and the others are all kinds of
# ReceiptNode, but this list is the complete set the engine understands.
# validate_receipt() rejects anything else.
ReceiptNodeType = Union[
    TextNode,
    ColumnsNode,
    SeparatorNode,
    QRNode,
    FeedNode,
    CutNode
]


@dataclass
class ReceiptIR:
    """
    A complete receipt: an ordered list of nodes.

    This is the only object the application needs to build. It is given
    to ``ReceiptPrinter.print_receipt()``, which does everything else.

    Attributes:
        version: the version of this data format. It is always 1 today
            and nothing reads it yet. It exists so that a future change
            to the format can be recognised.
        metadata: a dictionary for anything you want to attach, for
            example an order number. The engine does not use it today.
        nodes: the pieces of the receipt, printed from first to last.
            The order of the list is the order on the paper.
    """

    version: int = 1

    # As with TextNode.style above, default_factory gives every receipt
    # its own new dictionary and its own new list. (A plain "= {}" or
    # "= []" would be one object shared by every receipt.)
    metadata: dict = field(default_factory=dict)
    nodes: List[ReceiptNodeType] = field(default_factory=list)
