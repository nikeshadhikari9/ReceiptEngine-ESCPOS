"""
errors.py - the shared error hierarchy for the receipt engine.

WHAT IS THIS FILE FOR?
    Every error the engine raises *on purpose* (as opposed to
    unexpected bugs like AttributeError or TypeError) inherits from
    ReceiptEngineError. That means an application can catch every
    engine error with one clause::

        try:
            printer.print_receipt(receipt)
        except ReceiptEngineError as error:
            # handle it
            ...

    Or catch a specific kind if it wants to distinguish them::

        try:
            printer.print_receipt(receipt)
        except InvalidReceiptError as error:
            # the caller sent bad data; probably its bug
        except CapabilityError as error:
            # the printer cannot do what was requested; probably
            # fixable by changing the profile or the receipt
        except TransportError as error:
            # the printer is unreachable; probably transient

    The tree below is deliberately shallow. Every error is one level
    below ReceiptEngineError, except TextEncodingError, which is one
    level below BackendError. That second level exists because
    TextEncodingError is a *kind of* backend failure (the backend could
    not encode something), not a separate top-level category.

WHERE DOES IT FIT?
    This file has no dependencies. Every other module in the project
    imports from it. That is the whole reason it is a separate file:
    it stays free of engine logic and can be imported by anything.

    The hierarchy maps to the pipeline stages:

        ReceiptEngineError
        ├── InvalidReceiptError    ir/validation.py
        ├── InvalidProfileError    printer/printer_profile.py
        ├── LayoutError            compiler/layout_engine.py
        ├── CapabilityError        compiler/capability_resolver.py
        ├── PrinterMismatchError   printer/receipt_printer.py
        ├── BackendError           compiler/escpos_backend.py
        │   └── TextEncodingError  compiler/text_encoder.py
        └── TransportError         printer/transport.py

    Each stage raises only its own error type (plus whatever it
    inherits from), so an application that wants to react differently
    depending on which stage failed can do so without looking at
    exception messages.

HOW DO I USE IT?
    Read errors; do not usually raise them from application code. If
    you are extending the engine (a custom backend, a custom transport),
    inherit from the appropriate base:

        from errors import BackendError

        class MyBackendError(BackendError):
            \"\"\"Raised when my backend cannot encode an operation.\"\"\"

    If you are calling the engine, catch ReceiptEngineError to handle
    every engine failure uniformly, or catch a specific subclass if
    you want to act differently based on the failure stage.

IMPORTANT: ONE EXCEPTION MOVED.
    ``PrinterMismatchError`` used to be a bare ``ValueError`` in
    ``ReceiptPrinter.print_receipt``. That broke the "every engine
    error inherits from ReceiptEngineError" guarantee that this file's
    docstring advertises. It was moved here as a proper subclass so a
    caller who catches ``ReceiptEngineError`` (or
    ``PrinterMismatchError`` specifically) can now handle it without
    also having to catch ``ValueError``.

IMPORTANT: BACKEND-SPECIFIC ERRORS LIVE WITH THE BACKEND.
    ``ESCPosError`` is not in this file. It is defined in
    ``compiler/escpos_backend.py`` and inherits from ``BackendError``.
    The reason: this file is meant to be protocol-agnostic. A future
    ``ZPLBackend`` (Zebra printers) would define its own ``ZPLError``
    next to it, inheriting from ``BackendError``. That way, ``errors.py``
    does not grow one subclass per printer language, and each backend
    owns its specific error types.

    The cost of this arrangement is that a caller who wants to catch
    "any backend error, including ESCPosError" imports only
    ``BackendError`` (which is in this file), while a caller who wants
    to distinguish "ESCPOS-specific" from "generic backend" imports
    ``ESCPosError`` from the backend module. Both are reasonable; the
    choice depends on whether the caller knows which backend it is
    using.
"""


class ReceiptEngineError(Exception):
    """
    Base class for every error the receipt engine raises on purpose.

    Anything that inherits from this class is an error the engine
    detected and reported, not an accidental bug. A caller can
    therefore catch this one class and be sure it handles every engine
    failure, without also having to catch unrelated Python exceptions
    from third-party libraries, the standard library, or the
    application itself.

    The only exceptions to "every error the engine raises" are:
      * TypeError, ValueError, and similar from Python itself when
        the caller passes a fundamentally wrong type (e.g. calling
        ReceiptPrinter.print_receipt("hello")). Those are programmer
        bugs, not engine failures, and are intentionally not caught
        here so they surface during testing.
      * OSError from system calls, unless a stage wraps it. The
        NetworkTransport wraps OSError into TransportError, but a
        caller using a custom transport that does not wrap is
        responsible for its own behavior.
    """


class InvalidReceiptError(ReceiptEngineError):
    """
    The receipt data given by the application is not valid.

    Raised by ``validate_receipt()`` in ``ir/validation.py``, which is
    called at the start of ``LayoutEngine.layout()``. It means the
    caller's ``ReceiptIR`` had a malformed field: a non-string in a
    text field, an unknown alignment value, a control character in
    printable text, a negative feed count, and so on.

    The bug is almost always in the *application* (it built a ReceiptIR
    with bad data), not in the engine. Retrying the same receipt will
    fail the same way.

    This is distinct from ``LayoutError``, which means the data was
    syntactically valid but does not fit the printer. InvalidReceiptError
    is "the receipt is wrong"; LayoutError is "the receipt cannot be
    printed on this printer".
    """


class InvalidProfileError(ReceiptEngineError):
    """
    A printer profile is not valid.

    Raised by the validators in ``printer/printer_profile.py``. It
    means the JSON file (or hand-built profile) has an inconsistent
    value: a negative margin, a code page with a nonexistent codec, a
    duplicate page_id, a missing required key, and so on.

    Like InvalidReceiptError, the bug is in the *configuration data*,
    not in the engine. The fix is in the profile, not the code.

    This error is raised at profile construction time, so once a
    PrinterProfile exists, the engine guarantees its data is
    internally consistent.
    """

class InvalidReceiptDataError (ReceiptEngineError):
    """
    A printer profile is not valid.

    Raised by the validators in ``printer/printer_profile.py``. It
    means the JSON file (or hand-built profile) has an inconsistent
    value: a negative margin, a code page with a nonexistent codec, a
    duplicate page_id, a missing required key, and so on.

    Like InvalidReceiptError, the bug is in the *configuration data*,
    not in the engine. The fix is in the profile, not the code.

    This error is raised at profile construction time, so once a
    PrinterProfile exists, the engine guarantees its data is
    internally consistent.
    """

class LayoutError(ReceiptEngineError):
    """
    Receipt content cannot be laid out on this printer.

    Raised by ``LayoutEngine``. It means the receipt data was valid
    (a valid ReceiptIR), but the requested content cannot fit or cannot
    be expressed at this printer's physical dimensions: text is too
    wide for the paper, columns are too narrow to hold any character,
    margins consume the entire printable width, and so on.

    The fix is usually one of:
      * Use a wider paper printer.
      * Reduce the number or size of columns.
      * Use a smaller text size.
      * Remove or shrink margins.

    It can also be caused by a profile with pathological values
    (e.g. character_columns=1), in which case the fix is to correct
    the profile.
    """


class CapabilityError(ReceiptEngineError):
    """
    A required printer capability is unavailable.

    Raised by ``CapabilityResolver``. It means the receipt asks for
    something the printer cannot do: a QR code on a printer with
    neither native QR nor raster support, a cut on a printer without
    a cutter, and so on.

    Unlike LayoutError, this is not about fitting content on paper; it
    is about whether the printer can perform the operation at all.
    The fix is either to change the printer (use one that supports the
    capability) or to change the receipt (remove the operation).

    Note that CapabilityError can also be raised at resolver
    construction time if ``supported_qr_methods`` contains an unknown
    method name. In that case the bug is in the *application*
    (misconfigured backend capabilities), not in the receipt or the
    printer.
    """


class BackendError(ReceiptEngineError):
    """
    A backend could not turn the render plan into printer commands.

    Raised by backend implementations (e.g. ``ESCPosBackend``) when a
    *resolved* plan cannot be encoded. At this point the plan is
    fully decided: capabilities are checked, methods are chosen, and
    the only remaining step is translation to protocol bytes. If it
    fails here, the cause is usually:
      * A protocol limit (payload too large, module size out of range).
      * A bug in the plan construction (e.g. unresolved QROperation).
      * An encoding failure for text (see TextEncodingError below).

    This is the base class for backend errors across all protocols.
    A future ZPLBackend would raise ``ZPLError(BackendError)``, and a
    caller who wants "any backend failure" would catch ``BackendError``
    without needing to know which backend produced it.
    """


class TextEncodingError(BackendError):
    """
    Text contains a character the printer cannot print.

    Raised by ``TextEncoder``. It means a character in the receipt
    cannot be encoded in any of the printer profile's code pages, and
    the profile has no Unicode raster fallback enabled.

    This is a *kind of* BackendError because it happens during
    encoding, and a caller who catches BackendError catches it too.
    But it is worth its own subclass because the fix is different
    from other backend errors:
      * Add more code pages to the profile, or
      * Remove the character from the receipt, or
      * (in the future) enable unicode_raster_fallback.

    It is also one of the most likely errors a real user will hit, if
    they print customer-supplied text in a language the printer's
    default code pages do not cover. A specific exception type means
    the caller can produce a targeted error message like "this product
    name contains characters your printer cannot display".
    """


class TransportError(ReceiptEngineError):
    """
    Communication with the printer failed.

    Raised by transports (e.g. ``NetworkTransport``) when the bytes
    could not be delivered. On a network transport this covers:
      * Hostname resolution failure.
      * Connection refused / timeout.
      * The connection breaking mid-send.

    The original low-level ``OSError`` is available via
    ``exception.__cause__``, so callers who need to distinguish (for
    example) a DNS failure from a connection timeout can do so without
    changing the type of the error raised.

    TransportError is the only engine error that is *likely to be
    transient*. A retry is often the right response. By contrast,
    InvalidReceiptError, InvalidProfileError, LayoutError, and
    CapabilityError are almost always permanent for a given
    receipt/profile/printer combination.
    """


class PrinterMismatchError(ReceiptEngineError):
    """
    The render plan targets a different printer than the configured one.

    Raised by ``ReceiptPrinter.print_receipt`` when the ``RenderPlan``
    returned by the layout engine has a ``printer_id`` that does not
    match the ``printer_id`` of the configured printer profile.

    Under the default pipeline this cannot happen: ``LayoutEngine``
    sets ``render_plan.printer_id`` from the profile it was given, so
    the IDs always match. The check exists to catch a *custom* layout
    engine that returns a plan for the wrong printer, which would
    otherwise silently print with the wrong character widths and
    margins.

    This class used to be a bare ``ValueError``. That violated the
    "every engine error inherits from ReceiptEngineError" guarantee
    advertised in this file's docstring, so it was promoted to a
    proper subclass.
    """