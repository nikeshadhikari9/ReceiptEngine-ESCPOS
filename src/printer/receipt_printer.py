"""
receipt_printer.py - the public "print this receipt" entry point.

WHAT IS THIS FILE FOR?
    Every other file in the project does one job: layout, resolution,
    encoding, transport. This file composes them into the single call
    that 99% of callers will ever need:

        printer.print_receipt(receipt)

    It exists so the caller does not have to know the order in which to
    call LayoutEngine, CapabilityResolver, ESCPosBackend and Transport.
    It also exists so the collaborators can be swapped (for testing, or
    for a different backend) without the caller being aware.

WHERE DOES IT FIT?
    This is the top of the pipeline. It owns all the stages below:

        ReceiptIR
            -> LayoutEngine       (compiler/layout_engine.py)
            -> RenderPlan
            -> CapabilityResolver (compiler/capability_resolver.py)
            -> RenderPlan (resolved)
            -> ESCPosBackend      (compiler/escpos_backend.py)
            -> bytes
            -> Transport          (printer/transport.py)
            -> the wire, to the printer

    Everything below is reached through this class. If you import
    ReceiptPrinter and nothing else, you can print.

HOW DO I USE IT?
    The minimal path::

        from printer.printer_profile import load_printer_profile
        from printer.receipt_printer import ReceiptPrinter
        from printer.transport import NetworkTransport
        from printer.transport_config import TransportConfig
        from ir.receipt import ReceiptIR, TextNode

        profile = load_printer_profile("printer/epson_tm_t20iv.json")
        transport = NetworkTransport(TransportConfig(
            transport_type="network", host="192.168.1.100", port=9100,
        ))
        printer = ReceiptPrinter(profile, transport)

        result = printer.print_receipt(ReceiptIR(nodes=[
            TextNode(value="Hello, world"),
        ]))
        print(f"Sent {result.bytes_sent} bytes.")

    The result is a `PrintResult` describing what happened. If the
    engine fails, an exception of one of the ReceiptEngineError types
    is raised instead of a PrintResult; see the `print_receipt` method
    for the specific errors.

IMPORTANT: "SENT" DOES NOT MEAN "PRINTED".
    `print_receipt` returns when the transport has accepted the bytes.
    A network printer may still be printing when the method returns,
    may have run out of paper, or may have silently dropped the job.
    If you need to know whether paper actually moved, you need to
    query the printer's status separately (outside the scope of this
    engine today).

IMPORTANT: THE FIVE STAGES ARE NOT NEGOTIABLE IN ORDER.
    Layout must happen before resolution (the resolver reads operations
    from the layout plan). Resolution must happen before encoding (the
    backend rejects unresolved operations). Encoding must happen before
    sending (transports accept bytes, not plans). If you reorder or
    skip a stage, the engine will fail in confusing ways; the pipeline
    in print_receipt() is the intended contract.

NOTE ON THE PIPELINE
    Each stage is a pure function on its input:
      - LayoutEngine.layout(receipt, profile) -> RenderPlan
      - CapabilityResolver.resolve(plan, profile) -> RenderPlan
      - ESCPosBackend.render(plan, profile) -> bytes
      - Transport.send(bytes) -> int (bytes written)

    None of them mutates its input. This is what makes it safe to
    compose them; the printer holds no state between calls, and a
    caller can pass the same ReceiptIR to two ReceiptPrinters without
    one affecting the other.
"""

from dataclasses import dataclass
from typing import List

from printer.printer_profile import PrinterProfile
from compiler.layout_engine import LayoutEngine
from compiler.capability_resolver import CapabilityResolver
from compiler.escpos_backend import ESCPosBackend
from errors import PrinterMismatchError


@dataclass
class PrintResult:
    """
    What happened when a receipt was submitted.

    A successful call returns one of these. It does not mean "the
    printer physically printed"; it means "the transport accepted the
    bytes". See the `print_receipt` docstring for the distinction.

    Attributes:
        printer_id: the profile's printer_id, echoed back so the caller
            can log or verify which printer was used.
        bytes_sent: how many bytes the transport reported as written.
            For NetworkTransport this is len(printer_data) on success.
            A different transport may report differently.
        warnings: any warnings that accumulated during resolution, e.g.
            "QR code will be printed using raster fallback." Empty if
            nothing noteworthy happened. This is a copy of the plan's
            warnings, not a reference; the caller can mutate it safely.
    """

    printer_id: str
    bytes_sent: int
    warnings: List[str]


class ReceiptPrinter:
    """
    Compose the pipeline stages and print a receipt.

    One ReceiptPrinter is bound to one printer profile and one
    transport. To print to a different printer, build a new
    ReceiptPrinter with that printer's profile and transport.

    The class is stateless between calls: print_receipt() does not
    modify any attribute, so the same instance can be shared between
    threads (subject to the transport being thread-safe, which the
    default NetworkTransport is not).
    """

    def __init__(
        self,
        printer_profile: PrinterProfile,
        transport,
        layout_engine=None,
        capability_resolver=None,
        backend=None,
    ):
        """
        Build a printer bound to one profile and one transport.

        Args:
            printer_profile: the profile of the physical printer. This
                is where paper width, code pages and capability flags
                come from.
            transport: an object with a `send(bytes) -> int` method.
                NetworkTransport is the concrete implementation shipped
                with the engine; anything else with a compatible
                `send` will work (this is duck typing, not
                inheritance).

            layout_engine: optional override of the layout stage.
                Defaults to a plain LayoutEngine. Useful for testing
                and for future stages that need a different layout
                strategy.
            capability_resolver: optional override of the resolver.
                Defaults to a resolver configured with the backend's
                `supported_qr_methods` (see the comment in the body).
            backend: optional override of the byte encoder. Defaults
                to ESCPosBackend.

        NOTE ON DEPENDENCY INJECTION
            The three optional collaborators exist so that a test can
            replace any stage without touching the others. For example,
            test_capability_resolver.py injects a mock backend and a
            mock transport to verify the orchestrator wiring without
            needing real printer bytes. The defaults are chosen to
            work together, so a caller who supplies nothing gets a
            fully-functional printer.

            If you are writing tests, prefer injecting collaborators
            rather than monkey-patching class methods. Injection is
            explicit and does not affect other tests.
        """

        self.printer_profile = printer_profile
        self.transport = transport

        # Default to a real layout engine. The "or" pattern means the
        # caller can pass None explicitly, which is useful when the
        # value came from an optional argument or a config file.
        self.layout_engine = (
            layout_engine or LayoutEngine()
        )

        self.backend = backend or ESCPosBackend()

        # The default resolver is told what the backend can generate,
        # so it never picks a method the backend cannot produce. This
        # is what makes `CapabilityResolver()` self-consistent with the
        # default backend without any manual wiring by the caller.
        #
        # If a custom resolver is injected, the caller is responsible
        # for configuring it correctly. The engine does not enforce
        # consistency between an injected resolver and an injected
        # backend; that would require inspecting internal state.
        self.capability_resolver = (
            capability_resolver
            or CapabilityResolver(
                supported_qr_methods=self.backend.supported_qr_methods
            )
        )

    def print_receipt(self, receipt) -> PrintResult:
        """
        Compile a receipt and submit its bytes to the printer.

        This method does not guarantee that the printer physically
        printed the receipt. It reports successful byte submission.

        Args:
            receipt: a ReceiptIR. It is validated, laid out, resolved,
                encoded, and sent, in that order.

        Returns:
            A PrintResult describing what was sent. `bytes_sent` is
            whatever the transport reported (usually the number of
            bytes it wrote).

        Raises:
            InvalidReceiptError: the receipt data is malformed.
            LayoutError: the receipt does not fit this printer.
            CapabilityError: the printer cannot perform a requested
                operation (no cutter, no QR method, etc.).
            PrinterMismatchError: the layout engine returned a plan
                for a different printer_id (only possible with a
                custom layout engine).
            BackendError (and ESCPosError, TextEncodingError): the
                resolved plan could not be encoded into bytes.
            TransportError: the bytes could not be delivered to the
                printer (network error, etc.).
        """

        # 1. Convert ReceiptIR into a layout plan. The layout engine
        # also validates the receipt as its first step, so any malformed
        # data fails here with InvalidReceiptError.
        render_plan = self.layout_engine.layout(
            receipt,
            self.printer_profile,
        )

        # Ensure the plan targets the configured printer. The layout
        # engine sets printer_id from the profile it was given, so
        # under normal use this can never trigger. It exists to catch a
        # custom layout engine that returns a plan for a different
        # printer, which would otherwise silently produce a plan with
        # the wrong widths and margins.
        if render_plan.printer_id != self.printer_profile.printer_id:
            raise PrinterMismatchError(
                "Render plan printer ID does not match "
                "the configured printer profile."
            )

        # 2. Resolve hardware-dependent operations. Fills in
        # QROperation.method (native vs. raster) and rejects cut
        # operations on printers without a cutter. After this, every
        # operation in the plan is fully decided.
        resolved_plan = self.capability_resolver.resolve(
            render_plan,
            self.printer_profile,
        )

        # 3. Convert the resolved plan into ESC/POS bytes. This is the
        # only stage that knows about the wire format; everything
        # before it is protocol-agnostic.
        printer_data = self.backend.render(
            resolved_plan,
            self.printer_profile,
        )

        # 4. Submit the bytes through the transport. This is where the
        # bytes actually leave the process. A transport that raises
        # (e.g. TransportError from NetworkTransport) propagates the
        # exception; the caller sees it as a failure of the whole
        # print_receipt call.
        bytes_sent = self.transport.send(printer_data)

        # 5. Return the submission result. Warnings from resolution
        # (e.g. "QR will use raster fallback") are copied into the
        # result so the caller can log or display them.
        return PrintResult(
            printer_id=self.printer_profile.printer_id,
            bytes_sent=bytes_sent,
            warnings=list(resolved_plan.warnings),
        )