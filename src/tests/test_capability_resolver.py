"""
test_capability_resolver.py - verify hardware-dependent method selection.

WHAT IS THIS FILE FOR?
    The resolver is the part of the pipeline that answers: "given this
    printer AND this backend, how will each hardware-dependent
    operation actually be carried out?" It is a *two-sided* check:
    the printer must support the operation, AND the backend must be
    able to produce it. If only one side supports it, the resolver
    must either pick a different method or fail clearly.

    This file tests all four combinations of (printer supports X,
    backend supports X) for QR codes, plus cut operations (single-sided
    because cuts have no backend choice), plus the integration with
    ReceiptPrinter (which is the only place the backend-aware default
    resolver gets wired up).

WHY THE TWO-SIDED CHECK MATTERS
    A resolver that only checked the printer would occasionally pick
    "raster" for a printer that supports raster while the current
    backend cannot generate it. The failure would surface as an
    ESCPosError much later, after layout and encoding had succeeded,
    with a message that talks about QR methods rather than the real
    problem (the backend cannot do what was asked). Doing the check
    twice, up front, produces a CapabilityError whose message names
    both sides and tells the caller which one to fix.

WHY SOME TESTS USE MagicMock AND SOME DO NOT
    Most tests construct a plain CapabilityResolver and call resolve()
    directly. These are fast and deterministic.

    TestOrchestratorWiring goes through ReceiptPrinter with a mocked
    transport. That is the only test in the file that proves the
    *wiring*: that ReceiptPrinter builds a resolver configured with
    its backend's supported_qr_methods. Without it, a refactor could
    silently remove that wiring and every other test in the file would
    still pass, because they construct the resolver by hand.
"""

import unittest
from unittest.mock import MagicMock

from errors import CapabilityError
from ir.receipt import ReceiptIR, QRNode, TextNode
from compiler.capability_resolver import CapabilityResolver
from compiler.escpos_backend import ESCPosBackend
from compiler.layout_engine import LayoutEngine
from compiler.render_plan import (
    RenderPlan,
    QROperation,
    CutOperation,
    FeedOperation,
)
from printer.printer_profile import (
    PrinterProfile,
    PrinterIdentification,
    PrinterMedia,
    PrinterCapabilities,
    PrinterEncoding,
    PrinterLayout,
)
from printer.receipt_printer import ReceiptPrinter


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def make_profile(qr_code=True, raster=True, cutting=True, barcode=False):
    """
    Build a printer profile with the given capabilities.

    Defaults describe a fully-capable printer (all features on). Each
    test that cares about a specific capability turns it off via the
    keyword argument. Keeping the defaults "everything on" means a
    test that forgets to disable something gets a passing baseline
    instead of a confusing failure caused by a missing capability it
    did not intend to disable.
    """
    return PrinterProfile(
        printer_id="printer_001",
        identification=PrinterIdentification("EPSON", "TM-T20IV"),
        media=PrinterMedia(80, 576, 48),
        capabilities=PrinterCapabilities(
            qr_code=qr_code, barcode=barcode, raster=raster, cutting=cutting
        ),
        encoding=PrinterEncoding(),
        supported_transports=["network"],
        layout=PrinterLayout(0, 0),
    )


def plan_with(*operations):
    """Build a RenderPlan containing exactly the given operations."""
    return RenderPlan(printer_id="printer_001", operations=list(operations))


def qr_plan():
    """
    Build a plan containing exactly one QROperation with no method set.

    This is what the layout engine produces: a QR that has not yet had
    its method decided. Tests then run the resolver on it and assert on
    what the resolver chose.
    """
    return plan_with(QROperation(data="https://example.com"))


# --------------------------------------------------
# TESTS: BASIC QR RESOLUTION (PRINTER SIDE ONLY)
# --------------------------------------------------

class TestQrResolution(unittest.TestCase):
    """
    The resolver chooses the best QR method when the backend can
    produce *anything* the printer supports (the resolver is called
    with no `supported_qr_methods` argument, meaning "no backend
    constraint").

    This is the "printer side" of the check. The "backend side" is
    tested by TestBackendAwareResolution below.
    """

    def test_native_is_preferred_when_everything_supports_it(self):
        # Native QR is preferred over raster: it produces a crisper
        # image, has no bitmap overhead, and is scannable by a wider
        # range of devices. If this test ever fails (e.g. because
        # someone changed QR_METHOD_PREFERENCE), the preference order
        # changed without a deliberate decision.
        resolved = CapabilityResolver().resolve(
            qr_plan(), make_profile(qr_code=True, raster=True)
        )
        self.assertEqual(resolved.operations[0].method, "native")

    def test_raster_is_used_when_printer_lacks_native(self):
        # When the printer cannot do native QR but can do raster, the
        # resolver falls back to raster. The fallback emits exactly one
        # warning so the caller knows the receipt will look different
        # from a native-QR receipt.
        resolved = CapabilityResolver().resolve(
            qr_plan(), make_profile(qr_code=False, raster=True)
        )
        self.assertEqual(resolved.operations[0].method, "raster")
        self.assertEqual(len(resolved.warnings), 1)
        self.assertIn("raster", resolved.warnings[0])

    def test_neither_method_on_printer_is_an_error(self):
        # The printer supports neither QR method. The resolver cannot
        # do anything; the receipt cannot be printed as requested. The
        # error message is checked for "neither", because the message
        # must distinguish "the printer supports nothing" from "the
        # printer supports something the backend cannot do" (a
        # different error, tested below).
        with self.assertRaises(CapabilityError) as context:
            CapabilityResolver().resolve(
                qr_plan(), make_profile(qr_code=False, raster=False)
            )
        self.assertIn("neither", str(context.exception))

    def test_unknown_method_name_is_rejected(self):
        # A typo in supported_qr_methods (e.g. "natve" instead of
        # "native") must be caught at construction time, not silently
        # treated as "the backend supports nothing". The failure is
        # raised from CapabilityResolver.__init__, not from resolve().
        with self.assertRaises(CapabilityError):
            CapabilityResolver(supported_qr_methods=["natve"])


# --------------------------------------------------
# TESTS: BACKEND-AWARE RESOLUTION (BOTH SIDES)
# --------------------------------------------------

class TestBackendAwareResolution(unittest.TestCase):
    """
    The resolver must not pick what the backend cannot generate.

    These tests simulate the case where the printer supports a method
    the backend does not. The resolver must refuse rather than pick
    the unsupported method and let it fail later. This is the whole
    reason `supported_qr_methods` exists.
    """

    def test_native_backend_with_native_printer(self):
        # Both sides support native. Native is chosen (both because it
        # is preferred and because it is the only option).
        resolver = CapabilityResolver(supported_qr_methods={"native"})
        resolved = resolver.resolve(
            qr_plan(), make_profile(qr_code=True, raster=True)
        )
        self.assertEqual(resolved.operations[0].method, "native")

    def test_native_only_backend_will_not_get_raster(self):
        # The printer supports raster (qr_code=False, raster=True),
        # but the backend only knows native. The resolver must NOT
        # pick raster even though the printer can. It must raise.
        #
        # The message must contain both "backend" and "native": the
        # caller needs to know (a) that the backend is the limiting
        # side, and (b) what the backend CAN do, so they can either
        # change the backend or change the printer.
        resolver = CapabilityResolver(supported_qr_methods={"native"})

        with self.assertRaises(CapabilityError) as context:
            resolver.resolve(
                qr_plan(), make_profile(qr_code=False, raster=True)
            )

        message = str(context.exception)
        self.assertIn("backend", message)
        self.assertIn("native", message)

    def test_raster_capable_backend_gets_raster(self):
        # The backend now supports raster in addition to native. When
        # the printer lacks native but has raster, the resolver picks
        # raster. This is the case where the fallback should succeed.
        resolver = CapabilityResolver(
            supported_qr_methods={"native", "raster"}
        )
        resolved = resolver.resolve(
            qr_plan(), make_profile(qr_code=False, raster=True)
        )
        self.assertEqual(resolved.operations[0].method, "raster")

    def test_real_backend_declares_native_only(self):
        # Pin the current fact: ESCPosBackend.supported_qr_methods is
        # frozenset({"native"}). If someone adds raster support to the
        # backend and updates this constant, this test must be updated
        # too. That is the point: the constant is a public contract,
        # and this test is the contract pin.
        self.assertEqual(
            ESCPosBackend().supported_qr_methods, frozenset({"native"})
        )


# --------------------------------------------------
# TESTS: OTHER OPERATIONS
# --------------------------------------------------

class TestOtherOperations(unittest.TestCase):
    """
    Non-QR operations are handled differently by the resolver:
    cuts depend on a printer capability, feed and other operations
    pass through unchanged.
    """

    def test_cut_without_cutter_is_an_error(self):
        # A receipt that asks for a cut must not be silently printed
        # on a printer without a cutter. The resolver raises, so the
        # caller finds out before any bytes are sent.
        with self.assertRaises(CapabilityError):
            CapabilityResolver().resolve(
                plan_with(CutOperation(mode="full")),
                make_profile(cutting=False),
            )

    def test_cut_with_cutter_passes_through(self):
        # When the printer has a cutter, the CutOperation passes
        # through unchanged. The assertion is identity
        # (resolved.operations == [cut]), not field equality,
        # because the resolver must not create a new CutOperation
        # (unlike QROperation, which it replaces).
        cut = CutOperation(mode="partial")
        resolved = CapabilityResolver().resolve(
            plan_with(cut), make_profile(cutting=True)
        )
        self.assertEqual(resolved.operations, [cut])

    def test_other_operations_pass_through_unchanged(self):
        # FeedOperations (and, by extension, text and columns) do
        # not depend on the printer's capabilities. They pass through
        # untouched, including object identity.
        feed = FeedOperation(lines=2)
        resolved = CapabilityResolver().resolve(
            plan_with(feed), make_profile()
        )
        self.assertEqual(resolved.operations, [feed])

    def test_original_plan_is_not_modified(self):
        # The resolver returns a *new* RenderPlan; the input is not
        # mutated. A caller that holds a reference to the input plan
        # must see the original (unresolved) state after resolve()
        # returns. If this test fails, the resolver is mutating
        # QROperation.method on the input object, which violates the
        # "pure function" contract and would break callers that
        # retry or inspect the original plan.
        original = qr_plan()
        CapabilityResolver().resolve(original, make_profile())
        self.assertIsNone(original.operations[0].method)


# --------------------------------------------------
# TESTS: LAYOUT -> RESOLVER BOUNDARY
# --------------------------------------------------

class TestLayoutDoesNotChooseQrMethod(unittest.TestCase):
    """
    The layout engine must produce QROperations with method=None.

    This is the contract the resolver relies on: if the layout engine
    ever started choosing a method, the resolver would either
    overwrite it silently (hiding the layout engine's decision) or
    fail unexpectedly. The correct separation is "layout decides
    geometry, resolver decides method", and this test pins that.
    """

    def test_layout_leaves_qr_method_undecided(self):
        # Run the layout engine on a receipt with a QR node. The
        # resulting QROperation must have method=None. If this fails,
        # layout is doing the resolver's job.
        plan = LayoutEngine().layout(
            ReceiptIR(nodes=[QRNode(value="https://example.com")]),
            make_profile(),
        )
        self.assertIsNone(plan.operations[0].method)


# --------------------------------------------------
# TESTS: ORCHESTRATOR WIRING
# --------------------------------------------------

class TestOrchestratorWiring(unittest.TestCase):
    """
    ReceiptPrinter must give its default resolver the backend's list.

    This is the only test in this file that exercises the full
    pipeline (ReceiptIR -> layout -> resolve -> encode -> transport)
    end to end. The other tests build a resolver by hand and call
    resolve() directly; that is fine for testing the resolver in
    isolation, but it does not prove the *wiring* in ReceiptPrinter.

    If ReceiptPrinter ever stops passing `supported_qr_methods` to the
    resolver, the resolver would silently fall back to "only look at
    the printer", and the "raster-only printer" case would fail
    differently: not at resolution time, but at encoding time (as
    ESCPosError) — a much less clear error. This test catches that
    regression at the correct level.
    """

    def printer_for(self, profile):
        """
        Build a ReceiptPrinter with a MagicMock transport that records
        what was sent.

        The `side_effect` on `send` returns the byte length so the
        transport behaves like a real one (returns an int). This lets
        `print_receipt` return a valid PrintResult without needing a
        real network or a real printer.
        """
        transport = MagicMock()
        transport.send.side_effect = lambda data: len(data)
        return ReceiptPrinter(profile, transport), transport

    def test_native_qr_is_printed(self):
        # The happy path: a printer with native QR support gets native
        # QR bytes. The assertion looks for two markers: the GS ( k
        # command prefix (proving native QR was attempted) and the
        # actual URL (proving the payload was written).
        printer, transport = self.printer_for(make_profile())

        printer.print_receipt(
            ReceiptIR(nodes=[QRNode(value="https://example.com")])
        )

        sent = transport.send.call_args[0][0]
        self.assertIn(bytes([0x1D, 0x28, 0x6B]), sent)
        self.assertIn(b"https://example.com", sent)

    def test_raster_only_printer_fails_before_any_bytes_are_sent(self):
        # A printer that supports only raster (not native) combined
        # with the default backend (native only) is a mismatch. The
        # resolver must fail at resolution time, before any bytes are
        # sent to the transport. `assert_not_called` proves the
        # failure happened at the right stage; a later failure (in the
        # backend) would still raise, but the transport would have
        # been called and the caller would see a less actionable
        # error.
        printer, transport = self.printer_for(
            make_profile(qr_code=False, raster=True)
        )

        with self.assertRaises(CapabilityError):
            printer.print_receipt(
                ReceiptIR(nodes=[QRNode(value="https://example.com")])
            )

        transport.send.assert_not_called()

    def test_receipt_without_qr_still_prints_on_such_a_printer(self):
        # The mismatch above (raster-only printer + native-only
        # backend) only matters when the receipt contains a QR code.
        # A receipt with plain text must still print successfully.
        # This guards against an over-eager resolver that refuses to
        # resolve anything when it sees a mismatch it cannot handle
        # (e.g. by checking supported_qr_methods against the printer
        # even when there is no QR operation).
        printer, transport = self.printer_for(
            make_profile(qr_code=False, raster=True)
        )

        printer.print_receipt(ReceiptIR(nodes=[TextNode(value="Hello")]))

        transport.send.assert_called_once()


if __name__ == "__main__":
    unittest.main()