"""
capability_resolver.py - decide HOW each hardware-dependent operation will run.

WHAT IS THIS FILE FOR?
    The layout engine turns a receipt into a RenderPlan full of
    "operations", but for some operations it deliberately leaves a blank:
    it does not know whether the printer can print a QR code natively, or
    whether the backend can draw one as a bitmap. Those are hardware
    questions. This file answers them.

    After this file runs, every operation is fully decided. The backend
    never has to guess: a QROperation that arrives at the backend always
    has its .method set, and a CutOperation is only present if the printer
    actually has a cutter.

WHERE DOES IT FIT?
    ReceiptIR  (ir/receipt.py)
        -> LayoutEngine       (compiler/layout_engine.py)
        -> RenderPlan         (compiler/render_plan.py)
        -> CapabilityResolver (this file)          <- you are here
        -> ESCPosBackend      (compiler/escpos_backend.py)
        -> Transport          (printer/transport.py)

    The resolver sits between layout and the backend. Its only input is a
    RenderPlan plus a printer profile, and its only output is another
    RenderPlan (same shape, operations now resolved, extra warnings).

HOW DO I USE IT?
    You rarely call it yourself. ReceiptPrinter builds one for you and
    tells it what the backend can generate::

        from printer.receipt_printer import ReceiptPrinter
        printer.print_receipt(receipt)     # resolution happens inside

    If you are writing tests or your own pipeline::

        from compiler.capability_resolver import CapabilityResolver
        from compiler.escpos_backend import ESCPosBackend

        resolver = CapabilityResolver(
            supported_qr_methods=ESCPosBackend.supported_qr_methods,
        )
        resolved = resolver.resolve(render_plan, printer_profile)

    Passing `supported_qr_methods` is strongly recommended. If you omit
    it, the resolver only looks at the printer and may pick a method
    (e.g. "raster") that the backend cannot actually produce, which will
    then fail later with a less helpful error.

IMPORTANT: THIS FILE DOES NOT CHANGE THE APPLICATION'S RECEIPT.
    It never invents text, never resizes anything, never reorders
    operations. It only fills in blanks that were left on purpose. If you
    give it a receipt that asks for a cut on a printer with no cutter,
    it does not silently drop the cut: it raises CapabilityError, because
    silently losing a requested operation would print a wrong receipt.
"""

# `replace` creates a modified COPY of a dataclass instance without
# mutating the original. It is the "immutable update" pattern: the
# resolver receives a plan and returns a NEW plan, so a caller holding
# the original can still inspect it after the call. See the note
# "NOTE ON IMMUTABILITY" below.
from dataclasses import replace

# Type hints only; they describe what kind of value each parameter
# expects. Python does not enforce them at runtime.
from typing import Iterable, Optional

# The engine's own error type. Every failure in this file is a
# CapabilityError, which is a subclass of ReceiptEngineError; a caller
# can therefore catch the whole engine with one except clause.
from errors import CapabilityError

# The two operation types this file inspects. Everything else is passed
# through untouched.
from compiler.render_plan import (
    RenderPlan,
    QROperation,
    CutOperation,
)

# Every QR method the engine knows about, best choice first.
# "native" is preferred: the printer draws the QR itself, which is
# smaller, crisper, and lets the phone scanner resolve the modules
# exactly. "raster" is the fallback: the backend would need to draw the
# QR as a bitmap and send the bitmap; that is more work and slightly
# lossy, so it is only used when the printer has no native QR support.
#
# This tuple defines the ORDER OF PREFERENCE. Changing the order here
# changes the preference for the whole engine. Both strings here are also
# the only legal values for QROperation.method, so the tuple doubles as a
# whitelist for _validate_supported_methods() below.
QR_METHOD_PREFERENCE = ("native", "raster")


class CapabilityResolver:
    """
    Decide how each hardware-dependent operation will be carried out.

    A method can only be chosen if BOTH of these are true:

      1. the PRINTER supports it (read from the printer profile), and
      2. the BACKEND can actually generate it.

    The resolver learns about (1) from `printer_profile.capabilities`.
    It learns about (2) from `supported_qr_methods`, which the caller
    passes in. ReceiptPrinter passes its backend's list automatically,
    so the default setup is already safe.

    If `supported_qr_methods` is None, the resolver behaves as if the
    backend could generate ANY method the printer supports. That is only
    safe when the caller really does have a backend that can do
    everything; otherwise the resolver might choose "raster" for a
    printer that supports it while the backend does not, and the failure
    moves to a later, less clear stage.

    NOTE ON IMMUTABILITY
        The resolver never modifies the RenderPlan it was given. It
        builds a new list of operations and returns a new RenderPlan.
        Operations that do not need a decision are passed through
        unchanged (same object, not copied). Operations that do need a
        decision are produced by `dataclasses.replace(...)`, which
        returns a new instance of the same class. As a result, a caller
        can safely hold on to the original plan and inspect it later.
    """

    def __init__(
        self,
        supported_qr_methods: Optional[Iterable[str]] = None
    ):
        """
        Prepare the resolver.

        Args:
            supported_qr_methods: the set of QR method names the
                backend can actually generate, for example
                ``{"native"}`` for the ESC/POS backend. Pass None only
                if you truly do not want the backend constraint applied.
        """

        # None means "no backend constraint". We store None rather than
        # an empty set, because the two mean different things in
        # _resolve_qr(): None means "anything the printer supports is
        # fine", while an empty set would mean "the backend supports no
        # method at all" and would always fail. Storing the sentinel
        # keeps the distinction explicit.
        if supported_qr_methods is None:
            self.supported_qr_methods = None
            return

        # frozenset: like a set, but immutable and hashable. We want the
        # "no duplicates, fast membership test" of a set without allowing
        # the caller's list to be mutated later (which would silently
        # change this resolver's behaviour).
        methods = frozenset(supported_qr_methods)

        # Reject typos up front. Passing {"natve"} (missing "i") would
        # otherwise silently make every QR operation fail with a
        # confusing message about the backend not supporting anything.
        # Better to fail loudly here, at construction time, while the
        # developer still remembers what they typed.
        unknown = methods - set(QR_METHOD_PREFERENCE)

        if unknown:
            raise CapabilityError(
                f"Unknown QR method(s): {sorted(unknown)}. "
                f"Known methods: {list(QR_METHOD_PREFERENCE)}."
            )

        self.supported_qr_methods = methods

    def resolve(
        self,
        render_plan: RenderPlan,
        printer_profile
    ) -> RenderPlan:
        """
        Return a new RenderPlan whose operations are fully decided.

        For each operation:

          * QROperation    -> choose the best method the printer AND the
                              backend support, and record a warning if a
                              non-preferred method was chosen.
          * CutOperation   -> keep it if the printer has a cutter;
                              otherwise raise CapabilityError.
          * anything else  -> passed through unchanged.

        Existing warnings on the input plan are preserved; new ones are
        appended. The input plan is not modified.

        Raises:
            CapabilityError: if a QR code cannot be printed at all, or
                if a cut was requested on a printer without a cutter.
        """

        # Build the output list separately so the input plan's list is
        # never touched. If an exception is raised halfway through, the
        # caller's RenderPlan is still the original, unmodified object.
        resolved_operations = []

        # Copy the existing warnings rather than aliasing the list. With
        # `warnings = render_plan.warnings` (no copy) appending below
        # would mutate the caller's list, breaking the "immutable
        # resolution" promise.
        warnings = list(render_plan.warnings)

        # Pull the capabilities object out of the profile once. It never
        # changes inside this method, and reading it once is clearer than
        # reading `printer_profile.capabilities.X` at every branch.
        capabilities = printer_profile.capabilities

        for operation in render_plan.operations:

            # ----------------------------------
            # QR CODE RESOLUTION
            # ----------------------------------

            if isinstance(operation, QROperation):

                # _resolve_qr either returns a new QROperation with
                # .method set, or raises CapabilityError. It never
                # returns the same object with .method unchanged.
                resolved_qr = self._resolve_qr(
                    operation,
                    capabilities
                )

                resolved_operations.append(resolved_qr)

                # If the resolver fell back to raster, the receipt will
                # look slightly different from native QR (bigger, blockier).
                # Warn once per receipt, not once per QR, because the
                # caller only needs to know it happened at all.
                raster_warning = "QR code will be printed using raster fallback."

                if resolved_qr.method == "raster" and raster_warning not in warnings:
                    warnings.append(raster_warning)

            # ----------------------------------
            # CUT RESOLUTION
            # ----------------------------------

            elif isinstance(operation, CutOperation):

                # A cut is an all-or-nothing requirement: if the user
                # asked for a cut and the printer cannot cut, printing
                # the receipt would leave it hanging from the printer,
                # tangled with the next receipt. Failing loudly is the
                # only safe behaviour. Silently dropping the cut would
                # be worse, because the caller would not find out until
                # a support ticket came in.
                if not capabilities.cutting:
                    raise CapabilityError(
                        "Receipt requires paper cutting, "
                        "but the printer does not support cutting."
                    )

                resolved_operations.append(operation)

            # ----------------------------------
            # OTHER OPERATIONS
            # ----------------------------------

            else:
                # Text, columns, separators and feed do not depend on the
                # printer's capabilities. They pass through untouched.
                resolved_operations.append(operation)

        return RenderPlan(
            printer_id=render_plan.printer_id,
            operations=resolved_operations,
            warnings=warnings
        )

    # ----------------------------------
    # QR RESOLUTION
    # ----------------------------------

    def _resolve_qr(
        self,
        operation: QROperation,
        capabilities
    ) -> QROperation:
        """
        Pick the best QR method for one operation.

        Preference order is QR_METHOD_PREFERENCE. The first method that
        BOTH the printer supports and the backend can generate wins.

        Returns a new QROperation (same data, new method) if a usable
        method was found, or raises CapabilityError otherwise.

        NOTE ON WHY WE ASK BOTH SIDES
            It is not enough to ask the printer. A printer might support
            native QR while the backend only knows how to emit raster.
            Choosing "native" then would fail at the backend. It is also
            not enough to ask the backend. The backend might support
            raster while the printer cannot actually print bitmaps.
            Both sides are always consulted; that is the whole point of
            this class.
        """

        # Two-sided table: a method is usable only where this dict is
        # True. The keys must match QR_METHOD_PREFERENCE, so a future
        # addition to that tuple must also be added here. The tuple
        # itself is the single source of truth for "methods that exist".
        printer_can = {
            "native": capabilities.qr_code,
            "raster": capabilities.raster,
        }

        # Try the best method first. A method is usable only if the
        # printer supports it AND the backend can generate it.
        for method in QR_METHOD_PREFERENCE:

            if not printer_can[method]:
                continue

            if (
                self.supported_qr_methods is not None
                and method not in self.supported_qr_methods
            ):
                continue

            # dataclasses.replace builds a NEW QROperation with the same
            # data/size/alignment but method=the one we picked. The
            # original operation in the input plan is left untouched, so
            # the caller can still inspect "what was asked" (method=None)
            # separately from "what was decided".
            return replace(operation, method=method)

        # Nothing usable. Explain which side is the problem.

        # Which methods does the printer support at all? This drives the
        # wording of the two errors below: "the printer supports X" vs
        # "the printer supports nothing".
        printer_methods = [
            method for method in QR_METHOD_PREFERENCE
            if printer_can[method]
        ]

        if not printer_methods:
            # Case 1: the printer is the bottleneck. It cannot print a
            # QR code any way we know how.
            raise CapabilityError(
                "QR printing is not supported. "
                "The printer supports neither native QR "
                "commands nor raster printing."
            )

        # Case 2: the printer CAN print a QR code, but not in any way
        # the backend can generate. The message names both sides so the
        # reader knows which one to fix (backend vs printer profile).
        raise CapabilityError(
            "QR printing is not possible. "
            f"The printer supports {printer_methods}, but the backend "
            f"can only generate {sorted(self.supported_qr_methods)}."
        )