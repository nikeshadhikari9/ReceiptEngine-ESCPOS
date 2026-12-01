"""
receipt_data.py - load and validate the content of a receipt.

WHAT IS THIS FILE FOR?
    This module is the boundary between the receipt JSON file and
    application code. It reads the JSON, checks that its shape and
    values are valid, and returns a ReceiptData object that callers can
    use without parsing the file themselves.

WHERE DOES IT FIT?
    ReceiptData.json
        -> load_receipt_data()   reads and validates the file
        -> ReceiptData          provides validated receipt fields
        -> capture.py           converts those fields into ReceiptIR

HOW DO I USE IT?
    Load the JSON file (recommended)::

        from tools.receipt_data import load_receipt_data

        receipt_data = load_receipt_data("tools/ReceiptData.json")
        print(receipt_data.header["title"])

    Or build a validated object from a decoded dictionary::

        receipt_data = ReceiptData.from_dict(data)
        exported = receipt_data.to_dict()

IMPORTANT: INVALID DATA FAILS AT THE BOUNDARY.
    Missing fields, unknown fields, invalid value types, or broken item
    rows raise InvalidReceiptDataError before receipt construction or
    printing begins.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, NoReturn, Set, Tuple, Union

from errors import InvalidReceiptDataError


# These key sets define the fixed parts of the JSON format. Requiring
# exact keys catches missing data and spelling mistakes instead of
# silently ignoring them.
_TOP_LEVEL_KEYS = {"receiptid", "header", "body", "footer", "qr"}
_HEADER_KEYS = {"title", "subtitle", "pan", "date", "miti"}
_FOOTER_KEYS = {"row1col1", "row1col2", "row2", "row3"}

# Body rows can grow with the number of items, but every row must have a
# name column (col1) and a price column (col2).
_BODY_KEY_PATTERN = re.compile(r"row([1-9][0-9]*)col([12])")


def _fail(path: str, message: str) -> NoReturn:
    """Raise the repository's receipt-data error with a field location."""
    raise InvalidReceiptDataError(f"{path}: {message}")


def _validate_text(
    path: str, value: object, *, non_empty: bool = False
) -> str:
    """
    Verify a receipt field is text, optionally rejecting empty strings.

    Empty descriptive fields are allowed; identifiers and QR payloads
    call this helper with ``non_empty=True``.
    """
    if not isinstance(value, str):
        _fail(path, f"must be a string, got {type(value).__name__}.")
    if non_empty and not value.strip():
        _fail(path, "must not be empty.")
    return value


def _validate_section(
    name: str, section: object, expected_keys: Set[str]
) -> Dict[str, str]:
    """
    Validate a fixed-key object such as the header or footer.

    Rejecting both missing and unknown keys prevents typos from turning
    into fields that the receipt builder never reads.
    """
    if not isinstance(section, dict):
        _fail(name, f"must be an object, got {type(section).__name__}.")

    missing = expected_keys - section.keys()
    unknown = section.keys() - expected_keys
    if missing:
        _fail(name, f"missing required keys: {sorted(missing)}.")
    if unknown:
        _fail(name, f"unknown keys: {sorted(unknown)}.")

    for key, value in section.items():
        _validate_text(f"{name}.{key}", value)
    return dict(section)


def _validate_body(section: object) -> Dict[str, str]:
    """
    Validate item rows, requiring sequential row numbers and both columns.

    The JSON uses flat names like ``row1col1`` rather than a list. This
    check ensures rows are numbered from 1 without gaps and each item
    has both a description and a price.
    """
    if not isinstance(section, dict):
        _fail("body", f"must be an object, got {type(section).__name__}.")
    if not section:
        _fail("body", "must contain at least one item row.")

    row_numbers = set()
    for key, value in section.items():
        match = _BODY_KEY_PATTERN.fullmatch(key) if isinstance(key, str) else None
        if match is None:
            _fail("body", f"unknown item field {key!r}.")
        row_numbers.add(int(match.group(1)))
        _validate_text(f"body.{key}", value)

    expected_rows = set(range(1, max(row_numbers) + 1))
    if row_numbers != expected_rows:
        _fail("body", "item row numbers must start at 1 and be sequential.")

    for row_number in sorted(row_numbers):
        for column_number in (1, 2):
            key = f"row{row_number}col{column_number}"
            if key not in section:
                _fail("body", f"missing required key: {key}.")
    return dict(section)


def _validate_receipt_data(
    data: object,
) -> Tuple[str, Dict[str, str], Dict[str, str], Dict[str, str], str]:
    """
    Validate the full JSON object and return its fields in model order.

    The returned tuple matches the ReceiptData dataclass field order,
    allowing from_dict() to construct the model only after every section
    has passed validation.
    """
    if not isinstance(data, dict):
        _fail("receipt", f"must be an object, got {type(data).__name__}.")

    missing = _TOP_LEVEL_KEYS - data.keys()
    unknown = data.keys() - _TOP_LEVEL_KEYS
    if missing:
        _fail("receipt", f"missing required keys: {sorted(missing)}.")
    if unknown:
        _fail("receipt", f"unknown keys: {sorted(unknown)}.")

    receiptid = _validate_text("receiptid", data["receiptid"], non_empty=True)
    header = _validate_section("header", data["header"], _HEADER_KEYS)
    body = _validate_body(data["body"])
    footer = _validate_section("footer", data["footer"], _FOOTER_KEYS)
    qr = _validate_text("qr", data["qr"], non_empty=True)
    return receiptid, header, body, footer, qr


@dataclass
class ReceiptData:
    """
    Validated receipt fields matching the ``ReceiptData.json`` schema.

    header, body, and footer contain the same keys as their JSON
    sections. The data can be loaded from a file, built from a
    dictionary, or exported back to a JSON-compatible dictionary.
    """

    receiptid: str
    header: Dict[str, str]
    body: Dict[str, str]
    footer: Dict[str, str]
    qr: str

    def __post_init__(self) -> None:
        # Dataclass construction is public too, so validate objects made
        # directly in Python just like objects created by from_dict().
        _validate_receipt_data({
            "receiptid": self.receiptid,
            "header": self.header,
            "body": self.body,
            "footer": self.footer,
            "qr": self.qr,
        })

    @classmethod
    def from_dict(cls, data: object) -> "ReceiptData":
        """Create a validated receipt from a decoded JSON object."""
        return cls(*_validate_receipt_data(data))

    def to_dict(self) -> dict:
        """
        Export the receipt as a JSON-compatible dictionary.

        Each nested section is copied so changing the exported mapping
        does not modify this ReceiptData object's sections.
        """
        return {
            "receiptid": self.receiptid,
            "header": dict(self.header),
            "body": dict(self.body),
            "footer": dict(self.footer),
            "qr": self.qr,
        }


def load_receipt_data(path: Union[str, Path]) -> ReceiptData:
    """
    Read a receipt JSON file and return its validated data.

    Args:
        path: filesystem path (str or Path) to the JSON file.

    Raises:
        InvalidReceiptDataError: if the file cannot be read, decoded as
            UTF-8 JSON, or does not match the receipt-data schema.

    utf-8-sig also strips a UTF-8 byte-order mark, which some Windows
    editors add when saving JSON files.
    """
    try:
        with open(path, encoding="utf-8-sig") as file:
            data = json.load(file)
    except OSError as error:
        # Keep the original OS error chained so callers can inspect the
        # underlying reason, while identifying the receipt-data path.
        raise InvalidReceiptDataError(
            f"Cannot read receipt data file {str(path)!r}: {error}"
        ) from error
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        # Parsing and encoding failures both mean the file could not be
        # decoded into valid JSON text.
        raise InvalidReceiptDataError(
            f"Receipt data file {str(path)!r} is not valid JSON: {error}"
        ) from error

    # Parsing only proves this is syntactically valid JSON; from_dict()
    # also verifies the receipt-specific schema and field values.
    return ReceiptData.from_dict(data)


__all__ = ["ReceiptData", "load_receipt_data"]
