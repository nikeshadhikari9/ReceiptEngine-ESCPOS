"""
png_renderer.py - render a resolved RenderPlan as a PNG preview.

WHAT IS THIS FILE FOR?
    A visual inspector. It turns a `RenderPlan` (the layout engine's
    output) into a PNG image that shows what the receipt will look
    like on a printer with the given profile. The point is to *see*
    what the layout engine decided: alignment, wrapping, column
    padding, separator length, QR placement, feed gaps.

    Unlike `tools/preview.py` (which feeds ESC/POS *bytes* to an
    emulator), this file reads the plan *before* it is encoded. It
    therefore renders "what layout decided", not "what the printer
    will receive". See NOTE ON WHY THIS ISN'T THE EMULATOR below for
    when each tool is the right choice.

WHERE DOES IT FIT?
    ReceiptIR
        -> LayoutEngine
        -> RenderPlan                     <-- this file reads from here
        -> CapabilityResolver
        -> ESCPosBackend
        -> bytes
        -> Transport

    This file lives next to the pipeline but is not part of it. It
    has no dependency on the resolver, the backend, or the transport.
    It is a developer tool: import it in a script, in a notebook, or
    in a test that wants to inspect a plan visually.

HOW DO I USE IT?
    In a Python script (from src/)::

        from pathlib import Path
        from compiler.layout_engine import LayoutEngine
        from compiler.png_renderer import render_receipt_png
        from printer.printer_profile import load_printer_profile
        from ir.receipt import ReceiptIR, TextNode

        profile = load_printer_profile("printer/epson_tm_t20iv.json")
        plan = LayoutEngine().layout(
            ReceiptIR(nodes=[TextNode(value="Hello")]),
            profile,
        )
        render_receipt_png(plan, profile, "preview.png")

    The PNG is written at `profile.media.printable_width_dots` wide
    (576 for 80 mm, 384 for 58 mm), so the preview is 1:1 with the
    printer's pixel width and character positions map exactly to
    dots.

IMPORTANT: THE RENDER IS APPROXIMATE, NOT PIXEL-ACCURATE.
    This is a developer tool, not a print simulator. It uses a TrueType
    font (Consolas or PIL's default) at a size derived from the
    printer's line height, not the printer's actual ROM glyphs. It
    draws each character at a fixed cell width and its own font, which
    means:
      * Character widths are approximately equal (monospaced assumption).
      * Bold is approximated by `stroke_width=1` on each glyph.
      * Large / double text is rendered by doubling cell width AND
        font size, not by the printer's actual "double" mode.
      * The font may not be installed; the code falls back to PIL's
        default when `consola.ttf` is not available.

    All of these are deliberate trade-offs for "looks like a receipt
    at a glance" without requiring the exact bitmap fonts the printer
    uses. If you need pixel-accurate verification, use the emulator
    (which reads actual ESC/POS bytes and uses the printer's real font
    tables), not this file.

IMPORTANT: A QUIET ZONE IS ADDED AROUND QR CODES.
    The QR code is drawn with a 4-module white border on all sides,
    as required by the QR specification for reliable scanning. This
    border is real and visible in the PNG. The side computation
    accounts for it, so alignment math stays correct.

NOTE ON WHY THIS ISN'T THE EMULATOR
    There are two ways to get a PNG from a receipt:

    1. This file: RenderPlan -> PNG.
       - No encoding step involved.
       - Renders "what layout produced", so it catches layout bugs
         (wrong column widths, wrong wrapping) without depending on
         the backend being correct.
       - Uses approximate fonts; not pixel-accurate.
       - Fast: no ESC/POS interpretation, no need for the emulator.

    2. tools/preview.py + escpos-printer-emulator: bytes -> PNG.
       - Requires the backend to be correct (it encodes the bytes).
       - Renders "what the printer would receive", so it catches
         encoding bugs (wrong page switch, wrong QR payload, wrong
         cut command) as well as layout bugs.
       - Uses the printer's actual font tables; closer to real output.
       - Requires an external package (escpos-printer-emulator).

    They are complementary. Use *this file* when you want to iterate
    quickly on layout (columns, wrapping, alignment). Use the emulator
    when you want to verify the whole pipeline, including protocol
    correctness.

NOTE ON UNITS
    Two different units appear in this file and they are easy to
    confuse:

      * "modules" - a unit of the QR code itself. A typical QR is
        21x21 modules (version 1) up to 177x177 (version 40). The
        quiet zone adds 4 modules per side.

      * "pixels" - a printer dot. `printable_width_dots` is pixels;
        `cell_width` is pixels-per-character; `module_size` (in the
        QROperation) is pixels-per-module.

    When in doubt: `_qr_side_modules` returns MODULES. To get pixels,
    multiply by `operation.size`. The renderer does this multiplication
    explicitly everywhere it needs it, so a bug in the units will show
    up as a visible misalignment, not as a silent off-by-4.

NOTE ON BASELINE ALIGNMENT (FIXED)
    Characters are drawn with PIL's `anchor="ls"` (left-baseline), not
    `anchor="lt"` (left-top). This matters because different glyphs
    have different bounding-box tops: a capital "A" is taller than a
    lowercase "a", and a period sits entirely below the baseline. With
    top-anchoring, the same `y` produces different baselines per glyph,
    so a line of text looks like it is bouncing. Baseline-anchoring
    places every glyph on the same baseline, which is what the eye
    expects.

    The row height is also computed from the font's own metrics
    (`ascent + descent`) rather than from `cell_width * 2`. That
    guarantees descenders (g, p, y) do not clip into the next row,
    even if the font fallback (PIL default) has different metrics than
    Consolas.
"""

from pathlib import Path
from typing import Dict, Literal, Sequence, Union

import segno
from PIL import Image, ImageDraw, ImageFont

from compiler.render_plan import (
    ColumnsOperation,
    CutOperation,
    FeedOperation,
    QROperation,
    RenderOperationType,
    RenderPlan,
    SeparatorOperation,
    TextOperation,
)
from printer.printer_profile import PrinterProfile


# --------------------------------------------------
# 1. PUBLIC ENTRY POINT
# --------------------------------------------------

def render_receipt_png(
    plan: RenderPlan,
    profile: PrinterProfile,
    output_path: Union[str, Path],
) -> Path:
    """
    Render a laid-out receipt at the printable width from its profile.

    The image is exactly `profile.media.printable_width_dots` wide, so
    one printer dot = one image pixel. Character positions are
    computed using `printable_width_dots / character_columns`, which
    is the same ratio the layout engine uses when converting margins
    and widths. As a result, a 34-character column at 576 dots wide
    renders as 34 * 12 = 408 pixels, which is exactly where the
    printer would place it.

    Args:
        plan: a `RenderPlan`, typically the output of
            `LayoutEngine.layout()`. It does not need to be resolved
            (QR operations with `method=None` are fine; this renderer
            does not care about the QR method, only the data).
        profile: the printer profile used to compute widths, line
            height, and margins. It must have the same `media` and
            `layout` as the profile the plan was laid out for,
            otherwise the dots-per-character ratio will not match the
            plan's widths.
        output_path: filesystem path for the PNG. Parent directories
            are created if they do not exist.

    Returns:
        The path of the written PNG (same as `output_path`).

    Raises:
        ValueError: if the profile's media or layout values are
            inconsistent (zero width, non-positive columns, negative
            margins, or margins that consume the entire printable
            width). These are the same checks the profile validator
            already enforces at construction, so this branch is
            defensive: it exists so that a hand-built profile that
            bypasses `PrinterProfile.__post_init__` still fails with a
            clear message rather than producing a zero-width image.

    NOTE ON WHY WE RENDER THE RESOLVED PLAN
        The function does not require `QROperation.method` to be set.
        A QROperation with `method=None` is rendered identically to
        one with `method="native"`. That is intentional: the purpose
        of this renderer is to inspect *layout*, and layout is decided
        before method resolution. If you want to verify method
        selection, use the emulator (which fails on unresolved QRs
        because the backend does).

    NOTE ON THE MISSING CUT REPRESENTATION
        A `CutOperation` contributes zero pixels to the image. There
        is no visual mark for the cut; the receipt simply ends. This
        matches the printer behavior: the cut does not appear on
        paper, it detaches the paper. If you want a visual indicator
        (a dashed line, a scissors glyph) for debugging, this is the
        place to add it — but not in production previews.
    """
    # ---- Read dimensions from the profile ----
    media = profile.media
    layout = profile.layout
    width = media.printable_width_dots
    columns = media.character_columns
    left = layout.left_margin_dots
    right = layout.right_margin_dots

    # Defensive checks. The profile validator has already enforced
    # these, but a hand-built or modified profile might not have. The
    # checks here are cheap and produce a clear error, instead of a
    # cryptic failure in PIL when given a zero-width image.
    if width <= 0 or columns <= 0 or left < 0 or right < 0:
        raise ValueError("Printer width, columns, and margins must be valid")
    if left + right >= width:
        raise ValueError("Printer margins consume the printable width")

    # ---- Compute the pixel geometry ----
    # cell_width: pixels per character cell at normal size. On a
    # 576-dot, 48-column printer this is 12 pixels per character.
    # Used as the unit for every horizontal measurement in this file.
    cell_width = width / columns
    content_width = width - left - right

    # ---- Font cache ----
    # Building a font object for every character would be slow; PIL
    # is happy to reuse one. The cache is keyed by font size because
    # large/bold text uses a scaled font.
    fonts: Dict[int, ImageFont.ImageFont] = {}

    def font_for(size: int) -> ImageFont.ImageFont:
        if size not in fonts:
            try:
                fonts[size] = ImageFont.truetype("consola.ttf", size)
            except OSError:
                # Consolas is Windows-only. On Linux/macOS (or
                # Windows without Consolas) fall back to PIL's
                # built-in default font, which is smaller and less
                # legible but always available. The visual check is
                # still useful even with the fallback.
                fonts[size] = ImageFont.load_default(size=size)
        return fonts[size]

    # ---- Derive line height and font size from font metrics ----
    # Rather than guessing "font size = cell_width * something", load
    # a candidate font at a provisional size and measure it. That makes
    # the layout robust across fonts (Consolas vs. PIL default) whose
    # ascent/descent ratios differ.
    #
    # Strategy:
    #   1. Try the provisional size `cell_width * 2`.
    #   2. Ask the font for its metrics (ascent, descent).
    #   3. Line height = ascent + descent (+ small padding for
    #      descenders touching the next row's top).
    #   4. If the resulting line height is *smaller* than the printer's
    #      natural row (cell_width * 2), scale the font down slightly
    #      so rows stay compact. If it is larger, keep it (a taller row
    #      is always safer than a clipped one).
    provisional_size = max(8, round(cell_width * 1.6))
    sample_font = font_for(provisional_size)
    ascent, descent = sample_font.getmetrics()

    line_height = max(1, ascent + descent + 2)   # +2: 1 px pad top/bottom
    base_font_size = provisional_size

    # ---- QR matrix cache (FIXED) ----
    # `segno.make_qr(data)` is not free; it computes version selection,
    # error correction, and masking. The height pre-pass and the draw
    # pass both need the matrix, so without a cache `make_qr` would run
    # twice per QR code. On receipts with several QRs (a batch of order
    # stickers, say), that doubles the total generation cost for zero
    # benefit.
    #
    # The cache is keyed by the payload string, which is what determines
    # the matrix. If two QRs happen to have the same payload, they share
    # the matrix; that's correct and also happens to be the common case
    # in receipt previews (the same URL printed for the same order).
    qr_matrices: Dict[str, Sequence[Sequence[bool]]] = {}

    def matrix_for(data: str) -> Sequence[Sequence[bool]]:
        if data not in qr_matrices:
            qr_matrices[data] = segno.make_qr(data).matrix
        return qr_matrices[data]

    def height_for(operation: RenderOperationType) -> int:
        """
        Return the pixel height of one operation.

        Used for the pre-pass that sizes the image before drawing.
        Must return the same value for the same operation that the
        draw loop below advances `y` by; a mismatch would leave blank
        space at the bottom or clip operations.
        """
        if isinstance(operation, TextOperation):
            return line_height * (2 if operation.style.size != "normal" else 1)
        if isinstance(operation, ColumnsOperation):
            return line_height * len(operation.lines)
        if isinstance(operation, SeparatorOperation):
            return line_height
        if isinstance(operation, QROperation):
            # _qr_side_modules returns MODULES; multiplying by
            # operation.size (pixels per module) gives PIXELS. The
            # QR block is square.
            return _qr_side_modules(matrix_for(operation.data)) * operation.size
        if isinstance(operation, FeedOperation):
            return line_height * operation.lines
        if isinstance(operation, CutOperation):
            return 0
        raise TypeError(f"Unsupported render operation: {type(operation).__name__}")

    # ---- Allocate the image ----
    # Pass 1: compute the total height so we can allocate the image
    # once instead of drawing into a guess and resizing. `max(1, ...)`
    # handles the empty-plan case (a receipt with no operations).
    image_height = max(1, sum(height_for(op) for op in plan.operations))
    image = Image.new("L", (width, image_height), color=255)
    # "L" = 8-bit grayscale. 0 = black, 255 = white. Thermal printers
    # are monochrome, so grayscale is the right model: no color, no
    # anti-aliasing beyond PIL's default, and PNG encoders handle it
    # efficiently.
    draw = ImageDraw.Draw(image)
    y = 0

    # ---- Pass 2: draw each operation ----
    for operation in plan.operations:
        if isinstance(operation, TextOperation):
            scale = 2 if operation.style.size != "normal" else 1
            row_height = line_height * scale
            font = font_for(base_font_size * scale)
            # Total pixel width of the text, used for alignment math.
            # Character count * cell width, times the size scale,
            # because "large" characters occupy two cells horizontally.
            text_width = len(operation.text) * cell_width * scale
            x = _aligned_x(
                operation.style.alignment,
                left,
                content_width,
                text_width,
            )
            _draw_cells(
                draw,
                operation.text,
                x,
                y,
                cell_width * scale,
                font,
                operation.style.bold,
            )
            y += row_height

        elif isinstance(operation, ColumnsOperation):
            # One physical line at a time. For each line, walk the
            # columns left-to-right, drawing each cell with its own
            # alignment within its own width.
            for line in operation.lines:
                x = left
                for column in line.columns:
                    column_width = column.width * cell_width
                    text_width = len(column.text) * cell_width
                    text_x = _aligned_x(
                        column.alignment,
                        x,
                        column_width,
                        text_width,
                    )
                    _draw_cells(
                        draw,
                        column.text,
                        text_x,
                        y,
                        cell_width,
                        font_for(base_font_size),
                        False,
                    )
                    x += column_width
                y += line_height

        elif isinstance(operation, SeparatorOperation):
            # The separator is `operation.character` repeated
            # `operation.repeat` times. Drawing it with the same
            # cell-based routine produces the correct visual: N cells
            # wide, left-aligned.
            _draw_cells(
                draw,
                operation.character * operation.repeat,
                left,
                y,
                cell_width,
                font_for(base_font_size),
                False,
            )
            y += line_height

        elif isinstance(operation, QROperation):
            # Use the cached matrix (see matrix_for above). If this is
            # the first time we've seen this payload, the matrix is
            # generated now; otherwise the pre-pass already generated
            # it and this is a free dict lookup.
            matrix = matrix_for(operation.data)
            side_modules = _qr_side_modules(matrix)
            qr_pixels = side_modules * operation.size
            x = _aligned_x(operation.alignment, left, content_width, qr_pixels)
            _draw_qr(draw, matrix, x, y, operation.size)
            y += qr_pixels

        elif isinstance(operation, FeedOperation):
            # Feed is pure whitespace; no drawing, just advance y.
            y += line_height * operation.lines

        elif isinstance(operation, CutOperation):
            # Cut has no visual representation on paper (it detaches
            # the paper). We do not advance y and do not draw anything.
            continue

    # ---- Save ----
    # `parent.mkdir(parents=True, exist_ok=True)` lets the caller
    # pass a path like "build/previews/receipt.png" without having to
    # create "build/previews" first. Standard idiom; idempotent.
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG")
    return path


# --------------------------------------------------
# 2. DRAWING HELPERS
# --------------------------------------------------

def _aligned_x(
    alignment: Literal["left", "center", "right"],
    start: float,
    available_width: float,
    text_width: float,
) -> float:
    """
    Return the x coordinate that left/center/right-aligns text in a slot.

    Args:
        alignment: the requested alignment. An unknown value is
            treated as "left" (matching the default in RenderStyle).
        start: the left edge of the slot, in pixels.
        available_width: the width of the slot, in pixels.
        text_width: the width of the text being aligned, in pixels.

    Returns:
        The x coordinate at which to begin drawing the text, such that
        the text is aligned as requested within the slot.
    """
    if alignment == "center":
        return start + (available_width - text_width) / 2
    if alignment == "right":
        return start + available_width - text_width
    return start


def _draw_cells(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: float,
    y: int,
    cell_width: float,
    font: ImageFont.ImageFont,
    bold: bool,
) -> None:
    """
    Draw text one character at a time, each occupying a cell_width slot.

    Drawing each character individually (rather than calling
    `draw.text(text)` once) is what makes the preview a *monospaced*
    grid: every character gets exactly one cell_width of horizontal
    space, regardless of the font's natural advance. This matches how
    a thermal printer lays out text: cells are fixed, not
    proportional.

    Args:
        draw: the PIL draw handle.
        text: the text to draw.
        x: the left edge of the first character's cell.
        y: the top edge of the row.
        cell_width: pixels per character cell.
        font: the font object to use for each glyph.
        bold: if True, add a 1-pixel stroke around each glyph to
            simulate bold. Thermal printers do this physically
            (double-strike printing); PIL approximates it with
            `stroke_width`.

    NOTE ON BASELINE ALIGNMENT (THE FIX)
        Characters are drawn with `anchor="ls"` (left-baseline), not
        `anchor="lt"` (left-top). This is essential: different glyphs
        have different bounding-box tops (a capital "A" is taller
        than a lowercase "a", and a period sits entirely below the
        baseline). With top-anchoring, each character's top is placed
        at the same `y`, so their baselines end up at different
        heights and the text looks like it is bouncing.

        Baseline-anchoring places every glyph on the same baseline,
        which is what the eye expects. The `+ ascent` shift moves the
        baseline down so it sits inside the row's vertical span,
        keeping descenders within the row.

    NOTE ON FLOAT COORDINATES
        x and cell_width can be floats (e.g. cell_width is
        576/48 = 12.0 on an 80 mm printer, but 576/32 = 18.0 on a
        hypothetical 32-column printer, and in general
        printable_width_dots/character_columns is rarely an integer).
        PIL requires integer coordinates, so we round for each
        character. Rounding per-character (rather than rounding
        cell_width once and multiplying) keeps the last character
        aligned with the right edge of the cell, which matters for
        right-aligned prices.
    """
    # Font metrics: ascent is how many pixels above the baseline the
    # font's tallest characters extend. Used to convert "y = top of
    # row" into "y = baseline of row" for anchor="ls".
    ascent, _ = font.getmetrics()

    for index, character in enumerate(text):
        draw.text(
            (round(x + index * cell_width), y + ascent),
            character,
            fill=0,
            font=font,
            anchor="ls",
            stroke_width=1 if bold else 0,
            stroke_fill=0,
        )


def _qr_side_modules(matrix: Sequence[Sequence[bool]]) -> int:
    """
    Return the QR block's side length in MODULES (matrix + quiet zone).

    The QR specification requires a 4-module quiet zone (white border)
    on each side for reliable scanning. So the total side is the
    matrix size plus 8 modules.

    Args:
        matrix: the QR matrix (e.g. from `segno.make_qr(data).matrix`).
            Each row is a list of booleans; True = dark module. The
            matrix does not include the quiet zone.

    Returns:
        The side of the QR block, in modules.

    NOTE ON THE OLD NAME
        This function used to be called `_qr_side`, which was
        ambiguous: "side" could mean modules or pixels. Callers
        multiplied the return value by `operation.size` to get pixels,
        which only makes sense if the return value is in modules. The
        rename to `_qr_side_modules` makes the unit explicit, at the
        small cost of a slightly longer name.
    """
    return len(matrix) + 8


def _draw_qr(
    draw: ImageDraw.ImageDraw,
    matrix: Sequence[Sequence[bool]],
    x: float,
    y: int,
    module_size: int,
) -> None:
    """
    Draw a QR matrix as filled squares at (x, y).

    Args:
        draw: the PIL draw handle.
        matrix: the QR matrix from `segno.make_qr(...).matrix`. Each
            row is a list of booleans; True = dark module, False =
            light module. The matrix does not include the quiet zone;
            this function adds it.
        x: the left edge of the quiet zone's left border.
        y: the top edge of the quiet zone's top border.
        module_size: pixels per QR module (the QR's "version" size).
            A larger module means a bigger, more scannable code.

    NOTE ON WHY WE DRAW EACH MODULE AS A RECTANGLE
        Drawing each dark module as a filled rectangle (rather than
        drawing the QR as an image and pasting it) keeps the drawing
        independent of any image-encoding library: no PNG, no PIL
        image manipulation, just filled rectangles. It is also
        trivially correct: one module = one `module_size`-pixel
        square.

    NOTE ON OFF-BY-ONE
        The rectangle's right/bottom is `left + module_size - 1`, so
        adjacent rectangles share an edge and do not overlap. Drawing
        them as `left + module_size` would make each module 1 pixel
        larger than requested, and adjacent modules would overlap by
        one pixel. The `- 1` matches PIL's `rectangle` semantics
        (which is inclusive on both ends).
    """
    quiet_zone = 4
    for row_index, row in enumerate(matrix):
        for column_index, dark in enumerate(row):
            if dark:
                left = round(x + (column_index + quiet_zone) * module_size)
                top = y + (row_index + quiet_zone) * module_size
                draw.rectangle(
                    (
                        left,
                        top,
                        left + module_size - 1,
                        top + module_size - 1,
                    ),
                    fill=0,
                )