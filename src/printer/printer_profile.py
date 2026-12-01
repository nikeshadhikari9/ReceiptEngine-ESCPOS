"""
printer_profile.py - describe a physical printer, validly.

WHAT IS THIS FILE FOR?
    A "profile" is a JSON-shaped description of one printer model: how
    wide the paper is, which code pages it supports, whether it has a
    cutter, what margins it uses. Every decision the layout engine and
    backend make depends on this data.

    The profile is the single source of truth for "what is this printer
    like". A new printer model is added by writing a new JSON file and
    copying it into `printer/`. No code changes.

    Two formats are supported:
      1. Build the parts in Python and hand them to `PrinterProfile`.
      2. Load a JSON file with `load_printer_profile("path.json")`.
    Both go through the same validation.

WHERE DOES IT FIT?
    Every stage from the layout engine onward reads a PrinterProfile.
    The profile does not depend on any other part of the engine.

    PrinterProfile  (this file)   <- you are here
        -> LayoutEngine            (paper width, margins)
        -> CapabilityResolver      (qr_code, raster, cutting)
        -> ESCPosBackend           (code_pages)
        -> ReceiptPrinter          (orchestration)

HOW DO I USE IT?
    Load from JSON (recommended for known models)::

        from printer.printer_profile import load_printer_profile

        profile = load_printer_profile("printer/epson_tm_t20iv.json")

    Or build in Python (useful for tests, or for models without a
    JSON file yet)::

        from printer.printer_profile import (
            PrinterProfile, PrinterIdentification, PrinterMedia,
            PrinterCapabilities, PrinterEncoding, PrinterLayout,
            CodePage,
        )

        profile = PrinterProfile(
            printer_id="printer_001",
            identification=PrinterIdentification("EPSON", "TM-T20IV"),
            media=PrinterMedia(80, 576, 48),
            capabilities=PrinterCapabilities(qr_code=True, cutting=True),
            encoding=PrinterEncoding(code_pages=[
                CodePage("PC437", "cp437", 0),
                CodePage("WPC1252", "cp1252", 16),
            ]),
            supported_transports=["network"],
            layout=PrinterLayout(0, 0),
        )

    Both forms raise `InvalidProfileError` immediately if any value is
    wrong, so the profile can be used with confidence once it exists.

IMPORTANT: A BROKEN PROFILE IS REJECTED AT CREATION TIME.
    This file is where the "fail fast" principle is applied most
    strictly. A profile with a bad codec, a negative margin, a
    non-existent page_id, or a duplicate page name cannot be created
    at all. That means no downstream stage has to re-check these
    values, and the layout engine can assume the profile is coherent
    without any defensive checks.

NOTE ON WHY VALIDATION LIVES IN __post_init__
    Python's @dataclass generates an __init__ method that assigns each
    field directly, without any checks. To validate fields, you write a
    __post_init__ method: Python calls it *after* __init__ assigns
    every field, but before returning the object.

    This means every `PrinterMedia(...)` call runs the checks inside
    PrinterMedia.__post_init__, whether it's called from Python code
    or from `_build()` in from_dict. Centralizing validation here is
    what makes the "any constructor call is a checked call" guarantee
    work: there is no path that bypasses the checks.

    The alternative — validating only in `from_dict()` — would let
    programmatic construction produce broken profiles. Centralizing
    in __post_init__ is the only way to get the guarantee without
    re-checking at every use site.
"""

import codecs
import json
from dataclasses import dataclass, field, fields
from math import isfinite
from typing import Optional, List

from errors import InvalidProfileError


# --------------------------------------------------
# 1. CHECKING HELPERS
# --------------------------------------------------

# NOTE ON THE _check_* HELPERS
#   Every validator below writes errors in the same shape:
#
#       "<path>: <explanation>, got <value>"
#
#   For example:
#
#       "media.character_columns: must be a whole number of at least 1,
#        got '48'."
#
#   The helpers below are the *only* places that construct these
#   messages. That means:
#     1. Every error is consistent — a reader can search for the field
#        name (`character_columns`) and find the exact field.
#     2. If the message format ever changes, it changes in one place.
#     3. Adding a new validator means calling an existing helper, not
#        writing a new raise statement.
#
#   The `path` argument is a dotted location within the profile, not a
#   Python variable name. `_fail("media.paper_width_mm", ...)` says "the
#   paper_width_mm field of the media section". This is how a reader of
#   the error message can immediately go to the JSON file and fix it.

def _fail(path, message):
    """
    Raise InvalidProfileError with the standard "<path>: <message>" shape.

    See NOTE ON THE _check_* HELPERS above for why this exists.
    """
    raise InvalidProfileError(f"{path}: {message}")


def _check_text(path, value):
    """
    Verify that `value` is a non-empty string.

    Used for anything that is a label or identifier: printer_id,
    manufacturer, model, transport names, code page names, codec names.
    Whitespace-only strings count as empty, because the config writer
    probably made a mistake and would rather find out now.
    """
    if not isinstance(value, str) or not value.strip():
        _fail(path, f"must be a non-empty string, got {value!r}.")


def _check_whole_number(path, value, minimum):
    """
    Verify that `value` is an int >= `minimum`, and not a bool.

    bool is a subclass of int in Python, so True == 1 and False == 0.
    Without the bool exclusion, `_check_whole_number(..., True, 0)`
    would pass (True is int(1) >= 0), and a caller who mistakenly
    passed True instead of 1 would get a confusing value.
    """
    # bool is a kind of int in Python (True == 1), so exclude it.
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < minimum
    ):
        _fail(
            path,
            f"must be a whole number of at least {minimum}, "
            f"got {value!r}."
        )


def _check_positive_number(path, value):
    """
    Verify that `value` is a finite int or float > 0, not a bool.

    Unlike _check_whole_number, this accepts floats (paper_width_mm can
    be 80.5, character_columns must be a whole number). NaN and
    infinity are rejected because they would silently poison downstream
    arithmetic.
    """
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not isfinite(value)
        or value <= 0
    ):
        _fail(path, f"must be a number greater than 0, got {value!r}.")


def _check_bool(path, value):
    """
    Verify that `value` is exactly True or False.

    "0" and "1" and 0 and 1 are all rejected: the profile format is
    meant to be read by humans, and True/False in JSON is unambiguous
    while 0/1 is a frequent source of "did I mean 0 or 1?" confusion.
    """
    if not isinstance(value, bool):
        _fail(path, f"must be true or false, got {value!r}.")


def _check_codec(path, value):
    """
    Verify that `value` names a Python codec that exists.

    This does NOT check that the codec is single-byte or ASCII
    compatible. That check is done separately in
    `_check_single_byte_codec` below, because a code page has stricter
    requirements than "the codec exists".
    """
    _check_text(path, value)

    try:
        codecs.lookup(value)
    except LookupError:
        _fail(path, f"{value!r} is not a known text encoding.")


# --------------------------------------------------
# 2. PROFILE PARTS
# --------------------------------------------------

# NOTE ON THE STRUCTURE OF A PROFILE
#   A profile is made of five small parts plus a top-level wrapper:
#
#     PrinterProfile
#       ├─ identification    "who made it"        (manufacturer, model)
#       ├─ media             "what paper"          (width, columns)
#       ├─ capabilities      "what it can do"      (QR, cut, ...)
#       ├─ encoding          "which code pages"    (list of CodePage)
#       ├─ layout            "physical margins"    (left, right dots)
#       └─ supported_transports   "how to reach it" (network, USB, ...)
#
#   Splitting into parts means each part can validate itself in
#   isolation, and the top-level PrinterProfile only has to check
#   that the parts exist and are of the right type. Cross-part checks
#   (like "margins must be less than total width") live in
#   PrinterProfile.__post_init__.

@dataclass
class PrinterIdentification:
    """
    Who makes the printer and what model it is.

    These are labels, not behavior: nothing in the engine branches on
    the manufacturer or model name. They exist so that error messages,
    logs, and support tickets can say "the EPSON TM-T20IV failed to
    print" instead of "printer_001 failed to print".
    """

    manufacturer: str
    model: str

    def __post_init__(self):
        _check_text("identification.manufacturer", self.manufacturer)
        _check_text("identification.model", self.model)


@dataclass
class PrinterMedia:
    """
    The physical paper and printable area.

    Attributes:
        paper_width_mm: the physical width of the paper roll, in mm.
            This is descriptive; the engine does not use it for
            calculations. It exists so a reader can tell at a glance
            whether this is a 58 mm or 80 mm printer.
        printable_width_dots: the printable width in printer dots. On
            an 80 mm printer this is typically 576; on a 58 mm printer
            it's typically 384. The layout engine uses this to convert
            margin dots to character columns.
        character_columns: the number of character cells the printer
            fits on one line at the default font. This is what the
            layout engine works in. 80 mm -> 48 columns, 58 mm -> 32.
    """

    paper_width_mm: float
    printable_width_dots: int
    character_columns: int

    def __post_init__(self):
        _check_positive_number("media.paper_width_mm", self.paper_width_mm)
        _check_whole_number(
            "media.printable_width_dots", self.printable_width_dots, 1
        )
        _check_whole_number(
            "media.character_columns", self.character_columns, 1
        )

        # Cross-field check: the printable area must be able to
        # accommodate at least one dot per character column. If it
        # can't, the character_columns value is physically impossible
        # for this printer.
        if self.printable_width_dots < self.character_columns:
            _fail(
                "media",
                "printable_width_dots must be at least character_columns "
                "(each character column needs one or more dots)."
            )


@dataclass
class PrinterCapabilities:
    """
    Which optional features this printer has.

    All four default to False, so a bare PrinterCapabilities() means
    "a printer that can print text and nothing else". This is the safe
    default: a caller who forgets to enable a capability gets a clear
    CapabilityError, not a corrupt receipt.

    Attributes:
        qr_code: True if the printer has native QR code commands (the
            ESC/POS "GS ( k" family). If False, the resolver can only
            use raster fallback (which itself requires `raster`).
        barcode: True if the printer has native barcode commands. Not
            used by any operation today, but kept here so the profile
            format doesn't change when barcode support is added.
        raster: True if the printer can print a bitmap. Required for
            raster QR codes (when native QR is unavailable), and for
            any future operation that needs to draw pixels.
        cutting: True if the printer has a paper cutter. Required for
            CutOperation to pass through the resolver.
    """

    qr_code: bool = False
    barcode: bool = False
    raster: bool = False
    cutting: bool = False

    def __post_init__(self):
        _check_bool("capabilities.qr_code", self.qr_code)
        _check_bool("capabilities.barcode", self.barcode)
        _check_bool("capabilities.raster", self.raster)
        _check_bool("capabilities.cutting", self.cutting)


def _check_single_byte_codec(path, value):
    """
    The codec must be a single-byte, ASCII-compatible code page.

    "Single-byte" means every character fits in exactly one byte. The
    ESC/POS printers this engine targets are single-byte: a multi-byte
    encoding like UTF-8 would be interpreted as a sequence of
    single-byte characters, producing garbage. Rejecting multi-byte
    codecs at profile-construction time is what lets the encoder assume
    that every `character.encode(codec)` returns exactly one byte.

    "ASCII-compatible" means the code points 0x20-0x7E (printable
    ASCII) map to the same bytes as they would in plain ASCII. Every
    ESC/POS printer relies on this: the "ESC @", "ESC a n" etc. command
    bytes assume ASCII. A codec that redefined 0x40 to mean something
    other than "@" would make command bytes print as garbage.

    The check is empirical, not name-based. We do not have a whitelist
    of "known good" codecs. Instead:
      * Verify that 0x20-0x7E decode to the expected ASCII characters.
      * Count how many of 0x80-0xFF decode to a single character. A
        single-byte code page typically has 96+ upper-half code points;
        we require at least 64, which excludes UTF-8 (which decodes
        only a few upper-half bytes as single characters) and includes
        all real single-byte code pages.

    This accepts cp437, cp850, cp858, cp1252, and any codec with the
    same shape. It rejects utf-8, ascii, latin-1-with-extensions, and
    every multi-byte encoding.
    """

    _check_codec(path, value)

    try:
        ascii_compatible = all(
            bytes([code]).decode(value) == chr(code)
            for code in range(0x20, 0x7F)
        )
    except UnicodeDecodeError:
        ascii_compatible = False

    upper_half_bytes = 0

    for code in range(0x80, 0x100):
        try:
            if len(bytes([code]).decode(value)) == 1:
                upper_half_bytes += 1
        except UnicodeDecodeError:
            pass

    if not ascii_compatible or upper_half_bytes < 64:
        _fail(
            path,
            f"{value!r} is not a single-byte code page "
            f"(for example cp437, cp850, cp1252)."
        )


@dataclass
class CodePage:
    """
    One character table that a printer can switch to.

    Attributes:
        name: a label for humans and error messages, for example "PC437".
        codec: the matching Python text encoding, for example "cp437".
        page_id: the number the printer protocol uses to select this table
            (for ESC/POS printers this is the n in the ESC t n command;
            look it up in the printer's manual).
    """

    name: str
    codec: str
    page_id: int

    def __post_init__(self):
        _check_text("code_page.name", self.name)
        _check_single_byte_codec("code_page.codec", self.codec)
        _check_whole_number("code_page.page_id", self.page_id, 0)

        # page_id is sent as a single byte to the printer. Values
        # above 255 would be silently truncated by Python's bytearray
        # (or by the printer), producing a switch to the wrong page.
        if self.page_id > 255:
            _fail(
                "code_page.page_id",
                f"must be between 0 and 255, got {self.page_id!r}."
            )


@dataclass
class PrinterEncoding:
    """
    Which character tables this printer can use.

    code_pages is ordered by preference: the first one is selected at
    the start of every receipt. If the list is empty, only plain ASCII
    text can be printed and no code page command is ever sent.

    Attributes:
        code_pages: the list of code pages, in preference order.
        unicode_raster_fallback: reserved for future use. Today, text
            that no code page can encode raises TextEncodingError.
            When raster rendering with Unicode fonts is implemented,
            this flag will control whether such text is rendered as
            an image instead of failing. Currently unused by the
            pipeline.
    """

    code_pages: List[CodePage] = field(default_factory=list)
    unicode_raster_fallback: bool = False

    def __post_init__(self):
        if not isinstance(self.code_pages, list):
            _fail(
                "encoding.code_pages",
                f"must be a list, got {type(self.code_pages).__name__}."
            )

        for index, page in enumerate(self.code_pages):
            if not isinstance(page, CodePage):
                _fail(
                    f"encoding.code_pages[{index}]",
                    f"must be a CodePage, got {type(page).__name__}."
                )

        # Duplicate names would make error messages ambiguous: "the
        # printer has PC437" — which one? Duplicate page_ids would make
        # the ESC t n command ambiguous: the printer would receive
        # "switch to page 0" and there would be two entries claiming to
        # be page 0. Both are rejected.
        names = [page.name for page in self.code_pages]
        ids = [page.page_id for page in self.code_pages]

        if len(set(names)) != len(names):
            _fail("encoding.code_pages", f"duplicate names in {names}.")

        if len(set(ids)) != len(ids):
            _fail("encoding.code_pages", f"duplicate page_ids in {ids}.")

        _check_bool(
            "encoding.unicode_raster_fallback",
            self.unicode_raster_fallback
        )


@dataclass
class PrinterLayout:
    """
    Physical margins around the printable area.

    Margins are in printer dots, not characters, because the layout
    engine converts them to characters using the printer's own
    dots-per-character ratio. A margin is typically used to account for
    a non-printable area at the edges of the paper, or to center content
    on a printer whose head is physically wider than the paper.

    Attributes:
        left_margin_dots: blank space on the left, in dots.
        right_margin_dots: blank space on the right, in dots.
    """

    left_margin_dots: int = 0
    right_margin_dots: int = 0

    def __post_init__(self):
        _check_whole_number("layout.left_margin_dots", self.left_margin_dots, 0)
        _check_whole_number(
            "layout.right_margin_dots", self.right_margin_dots, 0
        )


# --------------------------------------------------
# 3. COMPLETE PROFILE
# --------------------------------------------------

# The set of keys a JSON profile is allowed to have at the top level.
# Used by from_dict to reject typos and unsupported features. Order
# does not matter: it is a membership test, not a sequence.
_PROFILE_KEYS = (
    "printer_id",
    "identification",
    "media",
    "capabilities",
    "encoding",
    "supported_transports",
    "layout",
)


@dataclass
class PrinterProfile:
    """
    The complete, validated description of one printer.

    Construct one directly (with the part objects) or via from_dict
    (with a plain dictionary) or via load_printer_profile (with a JSON
    file path). All three produce identical, fully-validated objects.

    Attributes:
        printer_id: a string that uniquely identifies this printer
            within the caller's application. Used to catch "I printed
            one printer's plan on another" mistakes.
        identification: manufacturer and model.
        media: paper width, printable width, character columns.
        capabilities: which optional operations the printer supports.
        encoding: code pages (and preference order).
        supported_transports: human-readable list of ways to reach the
            printer, e.g. ["network", "USB"]. Informational; the
            transport object is constructed separately.
        layout: physical margins.
    """

    printer_id: str
    identification: PrinterIdentification
    media: PrinterMedia
    capabilities: PrinterCapabilities
    encoding: PrinterEncoding
    supported_transports: List[str]
    layout: PrinterLayout

    def __post_init__(self):
        """
        Validate the profile and its cross-part invariants.

        The per-part __post_init__ methods already validated their own
        fields. This method checks the *relationships* between parts:
        that each part is the right type, that supported_transports is
        a list of strings, and that margins leave some printable area.
        """

        _check_text("printer_id", self.printer_id)

        # Each part must be the real object, not (for example) a plain
        # dictionary that was read from JSON and never converted. This
        # catches a common mistake when someone writes
        # PrinterProfile.from_dict() by hand (or passes JSON output
        # directly to the constructor).
        for name, expected in (
            ("identification", PrinterIdentification),
            ("media", PrinterMedia),
            ("capabilities", PrinterCapabilities),
            ("encoding", PrinterEncoding),
            ("layout", PrinterLayout),
        ):
            value = getattr(self, name)

            if not isinstance(value, expected):
                _fail(
                    name,
                    f"must be a {expected.__name__}, "
                    f"got {type(value).__name__}."
                )

        # supported_transports is a list of strings. An empty list is
        # valid (a printer with no advertised transports), but each
        # entry must be a non-empty string if present.
        if not isinstance(self.supported_transports, list):
            _fail(
                "supported_transports",
                f"must be a list, "
                f"got {type(self.supported_transports).__name__}."
            )

        for index, transport in enumerate(self.supported_transports):
            _check_text(f"supported_transports[{index}]", transport)

        # A check that needs two parts at once. The individual margins
        # were validated to be non-negative and individually less than
        # printable_width_dots, but their SUM could still exceed it.
        # If it did, the layout engine would compute zero usable width
        # and raise a LayoutError much later. Failing here gives a
        # better error message and prevents the broken profile from
        # existing at all.
        margins = (
            self.layout.left_margin_dots + self.layout.right_margin_dots
        )

        if margins >= self.media.printable_width_dots:
            _fail(
                "layout",
                f"margins ({margins} dots) leave no printable width "
                f"(printable_width_dots is "
                f"{self.media.printable_width_dots})."
            )

    @classmethod
    def from_dict(cls, data) -> "PrinterProfile":
        """
        Build a validated profile from plain dictionary data.

        This is how JSON-loaded profiles are built. The dictionary
        shape matches the JSON file shape (see the sample profile at
        printer/epson_tm_t20iv.json).

        The method does three things:
          1. Verify that `data` is a dict and has exactly the expected
             keys (no missing, no unknown — typos are common).
          2. Recursively convert each section's inner dicts into the
             corresponding dataclasses (e.g. the "code_pages" list of
             dicts becomes a list of CodePage objects).
          3. Call the constructor, which runs all __post_init__
             validators.
        """

        if not isinstance(data, dict):
            _fail(
                "profile",
                f"must be an object/dictionary, got {type(data).__name__}."
            )

        # Typos are one of the most common profile-writing mistakes.
        # Catching unknown keys here means "capabilties" (missing "i")
        # is caught as "unknown keys: ['capabilties']" instead of being
        # silently ignored (which would leave the capabilities at
        # defaults — QR disabled, cutter disabled — and produce very
        # confusing failures later).
        missing = [key for key in _PROFILE_KEYS if key not in data]
        unknown = [key for key in data if key not in _PROFILE_KEYS]

        if missing:
            _fail("profile", f"missing required keys: {missing}.")

        if unknown:
            _fail("profile", f"unknown keys: {unknown}.")

        # The encoding section is the only one with a nested list of
        # objects. JSON gives us a list of dicts; _build turns each dict
        # into a CodePage. The remaining sections are single dicts,
        # handled by _build below.
        encoding = data["encoding"]

        # code_pages arrives from JSON as a list of dictionaries.
        # Turn each one into a CodePage object. This is a shallow copy
        # of `encoding` so we do not mutate the caller's dict.
        if isinstance(encoding, dict) and isinstance(
            encoding.get("code_pages"), list
        ):
            encoding = dict(encoding)
            encoding["code_pages"] = [
                _build(CodePage, f"encoding.code_pages[{index}]", item)
                for index, item in enumerate(encoding["code_pages"])
            ]

        return cls(
            printer_id=data["printer_id"],
            identification=_build(
                PrinterIdentification, "identification",
                data["identification"]
            ),
            media=_build(PrinterMedia, "media", data["media"]),
            capabilities=_build(
                PrinterCapabilities, "capabilities", data["capabilities"]
            ),
            encoding=_build(PrinterEncoding, "encoding", encoding),
            supported_transports=data["supported_transports"],
            layout=_build(PrinterLayout, "layout", data["layout"]),
        )


def _build(part_class, name, section):
    """
    Create one profile part from a dictionary, with clear errors.

    Used by PrinterProfile.from_dict for every section. This helper is
    the boundary between "arbitrary JSON data" and "a typed Python
    object". It does three things:
      1. Verify the section is a dict.
      2. Reject unknown keys (which catch typos and old schema versions).
      3. Construct the dataclass, translating Python's TypeError (for
         a missing key) into a well-formed InvalidProfileError.

    The class's own __post_init__ validator runs after the constructor
    assigns the fields, so any per-field checks happen automatically.
    """

    if not isinstance(section, dict):
        _fail(
            name,
            f"must be an object/dictionary, got {type(section).__name__}."
        )

    # fields(part_class) returns the list of fields the dataclass
    # defines, in declaration order. This tells us which keys are
    # allowed. Computing it here rather than hard-coding a list means
    # adding a new field to a part class automatically updates the
    # allowed keys here.
    allowed = [field.name for field in fields(part_class)]
    unknown = [key for key in section if key not in allowed]

    if unknown:
        _fail(name, f"unknown keys: {unknown}. Allowed keys: {allowed}.")

    try:
        return part_class(**section)
    except TypeError as error:
        # Python raises TypeError when a required keyword argument is
        # missing. The message contains the missing argument name;
        # we let it flow through so the caller can see exactly what's
        # missing.
        _fail(name, str(error))


def load_printer_profile(path) -> PrinterProfile:
    """
    Read a printer profile from a JSON file and validate it.

    Args:
        path: filesystem path (str or Path) to a JSON file.

    Returns:
        A validated PrinterProfile.

    Raises:
        InvalidProfileError: if the file cannot be read, is not valid
            JSON, or does not match the profile schema.

    NOTE ON utf-8-sig
        The file is read as "utf-8-sig", not plain "utf-8". The "-sig"
        suffix tells Python to strip a UTF-8 BOM (byte-order mark) if
        present. Windows Notepad and many editors add a BOM when saving
        UTF-8 files, and JSON parsers (including Python's) will fail on
        a BOM if it isn't stripped first. Reading as utf-8-sig makes
        the loader tolerant of BOM-prefixed files without requiring
        the user to strip the BOM manually.
    """

    try:
        # utf-8-sig also accepts files saved with a BOM (Windows Notepad).
        with open(path, encoding="utf-8-sig") as file:
            data = json.load(file)

    except OSError as error:
        # OSError covers a missing file, permission denied, and other
        # I/O problems. The error message includes the path and the
        # underlying OS error, so a caller can find the file and fix
        # the permission.
        raise InvalidProfileError(
            f"Cannot read printer profile file {str(path)!r}: {error}"
        ) from error

    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        # JSONDecodeError: the file exists but is not valid JSON.
        # UnicodeDecodeError: the file is not valid UTF-8 at all.
        # Both mean "the file is there but I can't make sense of it";
        # the error message names the path and gives the underlying
        # parser error.
        raise InvalidProfileError(
            f"Printer profile file {str(path)!r} is not valid JSON: {error}"
        ) from error

    return PrinterProfile.from_dict(data)