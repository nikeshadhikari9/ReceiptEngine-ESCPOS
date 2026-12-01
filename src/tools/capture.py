"""
capture.py - build a sample receipt and save its bytes and PNG preview.

WHAT IS THIS FILE FOR?
    This is a development helper, not part of the engine. It loads
    ``ReceiptData.json``, builds the receipt, runs it through the full
    pipeline, and saves the resulting bytes and a printer-profile-sized
    PNG preview under ``printed_receipt/``.

    It is useful for:
      * Verifying the pipeline works end-to-end without a real printer.
      * Producing golden-file bytes to compare future changes against.
      * A reproducible sample for bug reports ("here is the receipt,
        here is the bytes it produced").

WHERE DOES IT FIT?
    This file is a *consumer* of the engine. It uses the public
    ReceiptPrinter interface, exactly like a real application would.
    It does not depend on any private internals.

    If anything in the pipeline breaks, this file will break loudly,
    because it exercises every stage in order.

HOW DO I USE IT?
    From the repository root::

        python main.py

    You should see::

        <N> bytes -> printed_receipt/receipts_bin/receipt.bin
        PNG preview -> printed_receipt/receipts_image/receipt.png

    The preview is rendered from the laid-out receipt plan, not decoded
    from the binary file. Its font rendering is an approximation.

IMPORTANT: THIS IS A SCRIPT, NOT A UNIT TEST.
    This module defines the capture workflow. The root ``main.py``
    creates a Capture object and calls ``run()``.

    Its purpose is *inspection*, not *verification*. If you want to
    verify the receipt, wrap the byte-writing part in a proper
    ``unittest.TestCase`` and compare against a checked-in golden
    file — see NOTE ON ADDING A GOLDEN TEST at the bottom of this file.

NOTE ON SAFE IMPORTS
    Importing this module defines the capture helpers but does not print
    or write files. Those actions happen only when ``Capture.run()`` is
    called.
"""

from pathlib import Path

from compiler.layout_engine import LayoutEngine
from printer.printer_profile import load_printer_profile
from printer.receipt_printer import ReceiptPrinter
from .receipt_data import ReceiptData, load_receipt_data
from .receipt_image import render_receipt_png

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


# The profile path, resolved relative to this file rather than the
# current working directory. `parents[1]` walks:
#
#     __file__            = .../src/tools/capture.py
#     parents[0]          = .../src/tools
#     parents[1]          = .../src
#
# so PROFILE always points at .../src/printer/epson_tm_t20iv.json,
# regardless of where Python was launched from. This is the same
# pattern used by test_profile_validation.py, for the same reason:
# relative paths that depend on CWD are fragile.
PROFILE = (
    Path(__file__).resolve().parents[1]
    / "printer"
    / "epson_tm_t20iv.json"
)
RECEIPTDATA = (
    Path(__file__).resolve().parent
    / "ReceiptData.json"
)


class RecordingTransport:
    """
    A transport that captures bytes instead of sending them to a printer.

    This is the smallest possible implementation of the transport
    interface: a `send` method that accepts bytes and returns an int.
    No base class, no inheritance; this is duck typing.

    The captured bytes accumulate in `self.sent`, so after
    `print_receipt` returns you can read them and do whatever you like
    (write to file, feed to an emulator, compare to a golden file).

    In production you would use NetworkTransport; this class exists
    only so the script does not require a printer.
    """

    def __init__(self):
        """Initialize the byte buffer to empty."""
        self.sent = b""

    def send(self, data):
        """Append the incoming bytes and report how many were accepted."""
        self.sent += data
        return len(data)


def build_sample_receipt(receipt_data: ReceiptData) -> ReceiptIR:
    """
    Build the receipt described by the validated JSON data.

    The structure (header / receipt details / items / total / QR / cut)
    mirrors what a real food-delivery receipt looks like.

        TextNode        (header and footer text)
        SeparatorNode   (section dividers)
        ColumnsNode     (items and total, 70/30 split)
        FeedNode        (2 times)
        QRNode          (1 code, centered)
        CutNode         (1 full cut)

    Every receipt node's fields are passed as keywords, not positional
    arguments. That is
    not style — it is required because every ReceiptNode subclass
    inherits the ``section`` field first, and a positional first
    argument would land in ``section`` rather than the field you meant.
    """

    header = receipt_data.header
    footer = receipt_data.footer
    nodes = [
        # Header: two centered lines, first one bold and double-size.
        # "double" is currently the same byte value as "large" in the
        # ESC/POS backend (0x11, double width and height), but the IR
        # keeps them distinct for future use.
        TextNode(
            value=header["title"],
            style=TextStyle(
                alignment="center",
                bold=True,
                size="double",
            ),
        ),

        TextNode(
            value=header["subtitle"],
            style=TextStyle(
                alignment="center",
                bold=False,
                size="normal",
            ),
        ),

        # Receipt details: left-aligned lines.
        TextNode(
            value=f"PAN: {header["pan"]}",
            style=TextStyle(
                alignment="left",
                bold=True,
                size="normal",
            ),
        ),

        TextNode(
            value=header["date"],
            style=TextStyle(
                alignment="left",
                size="normal",
            ),
        ),

        TextNode(
            value=header["miti"],
            style=TextStyle(
                alignment="left",
                size="normal",
            ),
        ),

        # Dashed separator (the "=" character). Visual style: heavier
        # than dotted, often used between sections.
        SeparatorNode(pattern="dashed"),
        TextNode(
                    value=f"Receipt: #{receipt_data.receiptid}",
                    style=TextStyle(alignment="center"),
                ),
        
    ]
    

    row_count = len(receipt_data.body) // 2
    for row_number in range(1, row_count + 1):
        nodes.append(ColumnsNode(columns=[
            ReceiptColumn(receipt_data.body[f"row{row_number}col1"], 70),
            ReceiptColumn(
                receipt_data.body[f"row{row_number}col2"], 30, "right"
            ),
        ]))

    nodes.extend([
        SeparatorNode(pattern="solid"),
        ColumnsNode(columns=[
            ReceiptColumn(footer["row1col1"], 70),
            ReceiptColumn(footer["row1col2"], 30, "right"),
        ]),
        TextNode(
            value=footer["row2"],
            style=TextStyle(alignment="center"),
        ),
        TextNode(
            value=footer["row3"],
            style=TextStyle(alignment="center"),
        ),
        FeedNode(lines=1),
        QRNode(value=receipt_data.qr, size=6),
        FeedNode(lines=3),
        CutNode(mode="full"),
    ])
    return ReceiptIR(nodes=nodes)


class Capture:
    """Load a receipt and save its ESC/POS bytes and PNG preview."""

    def run(self) -> None:
        """Run the receipt pipeline and save its generated outputs."""
        profile = load_printer_profile(PROFILE)
        receipt_data = load_receipt_data(RECEIPTDATA)
        transport = RecordingTransport()
        receipt = build_sample_receipt(receipt_data)

        plan = LayoutEngine().layout(receipt, profile)
        output_dir = Path(__file__).resolve().parents[2] / "printed_receipt"
        image_path = render_receipt_png(
            plan,
            profile,
            output_dir / "receipts_image" / "receipt.png",
        )

        printer = ReceiptPrinter(profile, transport)
        printer.print_receipt(receipt)

        binary_path = output_dir / "receipts_bin" / "receipt.bin"
        binary_path.parent.mkdir(parents=True, exist_ok=True)
        binary_path.write_bytes(transport.sent)

        print(f"{len(transport.sent)} bytes -> {binary_path}")
        print(f"PNG preview -> {image_path}")


# NOTE ON ADDING A GOLDEN TEST
#   This file produces bytes; it does not verify them. To turn it into
#   a real regression test:
#
#     1. Run this script once. Copy `receipt.bin` to a stable location
#        (e.g. `tests/golden/sample_receipt.bin`) and commit it.
#
#     2. Add a `unittest.TestCase` that:
#          - builds the same receipt (import build_sample_receipt)
#          - runs it through the pipeline
#          - compares the output to the golden file
#
#     3. If a code change intentionally alters the output, regenerate
#        the golden file and include it in the same commit as the
#        change, so the diff is visible in review.
#
#   That turns "I glanced at the bytes" into "any change to the
#   pipeline is a visible test failure". It is the single highest-value
#   addition to this file.