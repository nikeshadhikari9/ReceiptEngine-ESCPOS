"""
test_receipt_printer.py - verify the orchestrator wires stages correctly.

WHAT IS THIS FILE FOR?
    ReceiptPrinter is the only file that composes the pipeline. Its job
    is not to compute anything; it is to call four collaborators in the
    right order with the right arguments, and to short-circuit if any
    one of them fails. These tests exercise exactly that:

      * Does each stage get called with the right arguments?
      * Does a stage failure prevent subsequent stages from running?
      * Does the returned PrintResult contain the right data?
      * Is the PrinterMismatchError check effective?

    The tests are pure unit tests: every collaborator is a MagicMock.
    This is deliberate. A test of ReceiptPrinter that used real
    collaborators would test the whole pipeline (which is fine, but is
    done elsewhere: test_capability_resolver.py::TestOrchestratorWiring,
    test_layout_columns.py::TestColumnsThroughWholePipeline). This file
    isolates the orchestrator so a failure here points at the wiring,
    not at any stage's logic.

WHY MagicMock INSTEAD OF REAL COLLABORATORS
    With real collaborators, a bug in the layout engine would cause
    test_print_receipt to fail with an obscure message about widths
    rather than "ReceiptPrinter did not call layout()". Using mocks
    means each assertion points at a specific collaborator and a
    specific interaction. It also makes the tests fast: no encoding,
    no I/O, no plan construction.

WHY THE PRINTER_ID MISMATCH TEST IS HERE AND NOT IN THE RESOLVER TESTS
    ReceiptPrinter is the only place that compares the plan's printer_id
    to the profile's printer_id. The LayoutEngine always sets them to
    the same value, so the check is a no-op in normal use. It exists
    to catch a custom layout engine that returns a plan for the wrong
    printer. Only this file can exercise that path.
"""

import unittest
from unittest.mock import MagicMock

from printer.receipt_printer import ReceiptPrinter
from printer.receipt_printer import PrintResult

from printer.printer_profile import (
    PrinterProfile,
    PrinterIdentification,
    PrinterMedia,
    PrinterCapabilities,
    PrinterEncoding,
    PrinterLayout,
)
from errors import PrinterMismatchError

from compiler.render_plan import RenderPlan


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def create_printer_profile():
    """
    A printer profile with all capabilities on and no code pages.

    The profile is never actually used in these tests: every
    collaborator is mocked, so no stage reaches the profile. It exists
    because ReceiptPrinter requires a profile at construction time and
    compares the plan's printer_id against it.
    """
    return PrinterProfile(
        printer_id="printer_001",

        identification=PrinterIdentification(
            manufacturer="EPSON",
            model="TM-T20IV",
        ),

        media=PrinterMedia(
            paper_width_mm=80,
            printable_width_dots=576,
            character_columns=48,
        ),

        capabilities=PrinterCapabilities(
            qr_code=True,
            barcode=True,
            raster=True,
            cutting=True,
        ),

        encoding=PrinterEncoding(),

        supported_transports=["USB", "serial", "network"],

        layout=PrinterLayout(
            left_margin_dots=0,
            right_margin_dots=0,
        ),
    )


# --------------------------------------------------
# TESTS
# --------------------------------------------------

class TestReceiptPrinter(unittest.TestCase):
    """
    Verify ReceiptPrinter.print_receipt's orchestration contract.

    Every collaborator is a MagicMock, so a failure here means the
    orchestrator passed the wrong arguments or skipped a stage. Any
    failure *within* a stage would be caught by that stage's own
    tests, not here.
    """

    def setUp(self):
        """
        Build a fully-mocked pipeline.

        The mocks are pre-wired so that:
          - layout_engine.layout returns render_plan
          - capability_resolver.resolve returns resolved_plan
          - backend.render returns a fixed bytes object
          - transport.send returns the byte count

        With these defaults, print_receipt should succeed with no
        further setup. Individual tests override one mock's
        `side_effect` (to simulate a failure) or one mock's return
        value (to trigger the mismatch check).
        """
        self.profile = create_printer_profile()

        # The receipt itself is a MagicMock: ReceiptPrinter never
        # introspects it, it just passes it to layout_engine.layout.
        # A real ReceiptIR would work too, but adds construction cost
        # with no benefit, since no test here inspects the receipt.
        self.receipt = MagicMock()

        # The layout stage returns this plan. Note that its
        # printer_id matches the profile's ("printer_001"). If it did
        # not, print_receipt would raise PrinterMismatchError before
        # reaching the resolver (see the dedicated test below).
        self.render_plan = RenderPlan(
            printer_id="printer_001",
            operations=[],
            warnings=[],
        )

        # The resolver returns this plan. Its warnings list is
        # different from the input's (["Test warning"] vs []), so the
        # PrintResult.warnings assertion proves the orchestrator
        # reads warnings from the *resolved* plan, not the input one.
        self.resolved_plan = RenderPlan(
            printer_id="printer_001",
            operations=[],
            warnings=["Test warning"],
        )

        # The four collaborators. Each is a MagicMock that will be
        # called by print_receipt. We only care that they are called
        # with the right arguments; the assertions in
        # test_print_receipt do that.
        self.layout_engine = MagicMock()
        self.capability_resolver = MagicMock()
        self.backend = MagicMock()
        self.transport = MagicMock()

        # Wire the return values. Each mock returns a specific value
        # that the next stage expects, so the pipeline completes
        # without needing any real computation.
        self.layout_engine.layout.return_value = self.render_plan

        self.capability_resolver.resolve.return_value = (
            self.resolved_plan
        )

        self.backend.render.return_value = b"ESC/POS DATA"

        self.transport.send.return_value = len(b"ESC/POS DATA")

        # Inject all mocks into the ReceiptPrinter. Because
        # ReceiptPrinter accepts these as optional arguments, this
        # test class can bypass the entire real pipeline.
        self.printer = ReceiptPrinter(
            printer_profile=self.profile,
            transport=self.transport,
            layout_engine=self.layout_engine,
            capability_resolver=self.capability_resolver,
            backend=self.backend,
        )

    def test_print_receipt(self):
        """
        The happy path: every stage runs once, in order, with the
        right arguments; the returned PrintResult reflects the
        *resolved* plan's data.

        This is the most important test in the file. If it fails, the
        orchestrator is calling a stage with the wrong data (or not
        calling it at all). A subtle change to the pipeline order or
        the argument list would be caught here.
        """

        result = self.printer.print_receipt(self.receipt)

        # The layout stage receives the raw receipt and the profile.
        # assert_called_once_with checks both the arguments AND that
        # the call happened exactly once. A stage called twice (e.g.
        # a retry) would fail here.
        self.layout_engine.layout.assert_called_once_with(
            self.receipt,
            self.profile,
        )

        # The resolver receives the plan returned by layout (not the
        # receipt) and the profile.
        self.capability_resolver.resolve.assert_called_once_with(
            self.render_plan,
            self.profile,
        )

        # The backend receives the plan returned by the resolver
        # (not the input plan) and the profile.
        self.backend.render.assert_called_once_with(
            self.resolved_plan,
            self.profile,
        )

        # The transport receives the bytes produced by the backend.
        # It does not see the profile or the plans.
        self.transport.send.assert_called_once_with(
            b"ESC/POS DATA"
        )

        # The return value is a PrintResult carrying the resolved
        # plan's warnings and the transport's byte count.
        self.assertIsInstance(result, PrintResult)

        self.assertEqual(result.printer_id, "printer_001")
        self.assertEqual(result.bytes_sent, 12)
        self.assertEqual(result.warnings, ["Test warning"])

    def test_rejects_wrong_printer_id(self):
        """
        If the layout engine returns a plan for a different printer,
        print_receipt must raise PrinterMismatchError and must not
        call any downstream stage.

        This scenario cannot happen with the default LayoutEngine
        (which sets the plan's printer_id from the profile it was
        given). It exists for callers who inject a custom layout
        engine that might return the wrong plan, and this test pins
        both the exception type and the short-circuit behavior.
        """

        # Make the plan claim to be for a different printer.
        self.render_plan.printer_id = "another_printer"

        with self.assertRaises(PrinterMismatchError):
            self.printer.print_receipt(self.receipt)

        # The three downstream stages must not run. This is more than
        # just "the exception was raised": the short-circuit must
        # happen *before* any bytes go to the transport (or any plans
        # are resolved). Without these assertions, a buggy
        # implementation that raised PrinterMismatchError *after*
        # calling the resolver would still pass.
        self.capability_resolver.resolve.assert_not_called()
        self.backend.render.assert_not_called()
        self.transport.send.assert_not_called()

    def test_transport_error_propagates(self):
        """
        If the transport raises, print_receipt propagates the
        exception. It does not wrap it, retry it, or convert it to
        something else.

        The test uses OSError (not TransportError) on purpose: it
        proves that *any* exception raised by the transport bubbles up
        unchanged. If a future change started wrapping transport
        exceptions in something else, this test would fail because
        the raised type would no longer be OSError.

        A real NetworkTransport raises TransportError, not OSError;
        this test uses OSError to make the "does not wrap"
        contract explicit. See test_transport.py for how real
        transports behave.
        """

        # Configure the transport to fail on its first call.
        self.transport.send.side_effect = OSError(
            "Connection failed"
        )

        with self.assertRaises(OSError):
            self.printer.print_receipt(self.receipt)

    def test_backend_error_prevents_sending(self):
        """
        If the backend fails to encode, print_receipt raises the
        backend's exception and never calls the transport.

        This is the key safety property: a failure during encoding
        must not send a partial receipt. If the transport were called
        before the backend failed, half the bytes might reach the
        printer with no way to un-send them.
        """

        # Import locally to avoid pulling ESCPosError into the module
        # top when only this test needs it. Also keeps the import
        # graph obvious: this test is the only one that references a
        # backend-specific error type.
        from compiler.escpos_backend import ESCPosError

        self.backend.render.side_effect = ESCPosError(
            "Encoding failed"
        )

        with self.assertRaises(ESCPosError):
            self.printer.print_receipt(self.receipt)

        # The critical assertion. Without it, a buggy implementation
        # that caught the backend error and still called the transport
        # with whatever partial data had been built would pass this
        # test. Asserting not_called prevents that.
        self.transport.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()