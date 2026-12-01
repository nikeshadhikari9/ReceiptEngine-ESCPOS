"""
test_backend_state.py - verify ESCPosBackend holds no per-receipt state.

WHAT IS THIS FILE FOR?
    The backend claims to be stateless: `ESCPosBackend` keeps no data
    between render() calls, so two threads can share one backend, and a
    render() that starts while another is running does not corrupt
    either. These tests assert that claim by trying to break it.

    The most important test is `test_render_inside_another_render_...`:
    it makes the backend render one receipt *while it is in the middle
    of rendering another*, and asserts that neither output changes.
    A backend that kept its buffer or current code page as an instance
    attribute would fail this test immediately.

WHY THIS MATTERS
    If the backend held state, the bug would be nasty: it would appear
    only under concurrent load (two threads printing at once), or only
    when a render triggered another render (re-entrancy). Neither
    scenario is easy to reproduce from a bug report, and both produce
    wrong receipts that look fine to the printer. Catching the bug here
    means it never reaches a customer.

WHY SOME TESTS USE THREADS AND SOME DO NOT
    The "renders inside a render" test triggers re-entrancy on the
    same thread, so it does not need threading. That makes it
    deterministic: it either corrupts the buffer or it does not,
    every single run. The thread test exercises the same property
    under real concurrency, but concurrency bugs are timing-dependent,
    so it is slower and can occasionally pass by luck. Running both
    gives the best of each: one deterministic and one realistic.
"""

import threading
import unittest

from compiler.escpos_backend import ESCPosBackend, ESCPosError
from compiler.render_plan import (
    RenderPlan,
    TextOperation,
    QROperation,
)
from printer.printer_profile import (
    PrinterProfile,
    PrinterIdentification,
    PrinterMedia,
    PrinterCapabilities,
    PrinterEncoding,
    PrinterLayout,
)


# --------------------------------------------------
# FIXTURES
# --------------------------------------------------

def make_profile():
    """A minimal valid printer profile for the statelessness tests."""
    return PrinterProfile(
        printer_id="printer_001",
        identification=PrinterIdentification("EPSON", "TM-T20IV"),
        media=PrinterMedia(80, 576, 48),
        capabilities=PrinterCapabilities(qr_code=True, cutting=True),
        encoding=PrinterEncoding(),
        supported_transports=["network"],
        layout=PrinterLayout(0, 0),
    )


def text_plan(*texts):
    """
    Build a RenderPlan with one TextOperation per string argument.

    Used by the re-entrancy test: the test replaces one of the text
    strings with a Sneaky subclass whose `encode` triggers a nested
    render. The resulting plan is otherwise identical to a plain
    text plan, which is what makes the byte comparison valid.
    """
    return RenderPlan(
        printer_id="printer_001",
        operations=[TextOperation(text=text) for text in texts],
    )


# --------------------------------------------------
# TESTS: STATELESSNESS
# --------------------------------------------------

class TestBackendHoldsNoState(unittest.TestCase):
    """
    The backend must not store per-receipt data on the backend object.

    All per-receipt state (output buffer, current code page, encoder)
    lives on a _RenderJob created fresh for each render() call. The
    backend object itself carries only the class-level constant
    `supported_qr_methods` and no per-receipt data.

    These tests would fail immediately if a future refactor moved
    the buffer or the code page onto `self` for convenience. The
    consequence would be "printing two receipts at once corrupts both"
    — a bug that is very hard to reproduce from a bug report.
    """

    def setUp(self):
        self.backend = ESCPosBackend()
        self.profile = make_profile()

    def test_backend_keeps_nothing_between_renders(self):
        # After a render, the backend object's __dict__ must not
        # contain any attribute whose name suggests per-receipt state.
        # "output" and "encoding" are the two attributes that used to
        # exist on the backend before the statelessness refactor; their
        # reappearance would be a regression.
        self.backend.render(text_plan("hello"), self.profile)

        self.assertNotIn("output", vars(self.backend))
        self.assertNotIn("encoding", vars(self.backend))

    def test_render_inside_another_render_does_not_corrupt_either(self):
        """
        While the backend is in the middle of printing receipt A, we make
        it render receipt B on the same backend object. With shared state
        this wiped A's buffer. Now A must come out exactly as if B had
        never happened.

        HOW THE SNEAKY TRICK WORKS
            The backend encodes text with `text.encode(...)` internally.
            `Sneaky` subclasses `str` and overrides `encode`. The
            override, *on its first call only*, triggers a nested
            render() of a different receipt, then delegates to the
            original `str.encode`.

            The guard `if not triggered` is essential: without it, the
            nested render's text would trigger another nested render,
            which would trigger another, and so on until Python's
            recursion limit.

            The comparison is between two renders:
              expected = render(plain plan "FIRST", "SECOND")
              actual   = render("FIRST", Sneaky("SECOND"))
            If the backend is stateless, the Sneaky override fires
            exactly once (during the second operation), the nested
            render runs, and the outer render continues with a fresh
            buffer that was never touched. The result is byte-identical
            to the plain render. If the backend is not stateless, the
            nested render resets the shared buffer mid-flight, and the
            outer render's output is truncated or missing.

            NOTE ON WHY THIS TEST WORKS ONLY WITHOUT CODE PAGES
                The nested render is triggered by the Sneaky override
                of `encode`. If the profile had code pages, the encoder
                would call `character.encode(page.codec)` per character,
                and the characters are plain `str`, not `Sneaky`. The
                override would never fire and the test would silently
                pass without testing anything. The profile here has no
                code pages, so the encoder calls `text.encode("ascii")`
                on the whole string, which is the Sneaky instance. Keep
                the profile in `make_profile()` free of code pages, or
                this test stops testing what it claims to test.
        """
        backend = self.backend
        profile = self.profile
        other_plan = text_plan("OTHER RECEIPT")
        triggered = []

        class Sneaky(str):
            def encode(self, *args, **kwargs):
                if not triggered:
                    triggered.append(True)
                    backend.render(other_plan, profile)
                return super().encode(*args, **kwargs)

        expected = backend.render(text_plan("FIRST", "SECOND"), profile)
        actual = backend.render(text_plan("FIRST", Sneaky("SECOND")), profile)

        # Both assertions matter:
        #   triggered: proves the nested render actually ran (otherwise
        #              the test is a no-op).
        #   actual == expected: proves the nested render did not corrupt
        #              the outer render's output.
        self.assertTrue(triggered)
        self.assertEqual(actual, expected)

    def test_many_threads_can_share_one_backend(self):
        # Eight threads, each rendering its own receipt 300 times.
        # If the backend had any shared state, the outputs would drift
        # between iterations. A single mismatch is recorded in
        # `failures`, which the main thread asserts is empty.
        #
        # Why 8 threads and 300 iterations? Eight is enough to expose
        # contention on most machines; 300 is enough iterations that a
        # race condition is very likely to manifest at least once
        # across all threads. Increasing either number makes the test
        # slower; decreasing makes it flakier (a bug could slip through
        # by timing luck).
        backend = self.backend
        profile = self.profile
        failures = []

        def worker(number):
            plan = text_plan(f"RECEIPT {number}", "x" * 40)
            expected = backend.render(plan, profile)

            for _ in range(300):
                if backend.render(plan, profile) != expected:
                    failures.append(number)
                    return

        threads = [
            threading.Thread(target=worker, args=(n,)) for n in range(8)
        ]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        # The failures list is written from multiple threads. In CPython,
        # list.append is atomic enough for this use (no lock needed),
        # and we only assert after all threads have finished anyway.
        self.assertEqual(failures, [])


# --------------------------------------------------
# TESTS: QR ERROR MESSAGES
# --------------------------------------------------

class TestBackendQrChecks(unittest.TestCase):
    """
    When the backend is handed an unresolvable or unsupported QR
    operation, the error message must point at the *right component*.

    This is a documentation test, not a behavior test. The behavior
    (raise ESCPosError) is asserted elsewhere; these tests assert that
    the message tells the reader what to fix. A future refactor that
    changes the message text is allowed; a refactor that removes the
    reference to the resolver, or stops listing the supported methods,
    is not.
    """

    def render_qr(self, method):
        # Small helper so each test can specify only what differs
        # (the `method`), not the full plan construction.
        plan = RenderPlan(
            printer_id="printer_001",
            operations=[QROperation(data="https://example.com",
                                    method=method)],
        )
        return ESCPosBackend().render(plan, make_profile())

    def test_unresolved_qr_message_points_at_the_resolver(self):
        # A QROperation with method=None means the caller bypassed the
        # pipeline (which always sets the method). The error message
        # must name CapabilityResolver, because that is the component
        # the caller needs to look at. An error that just said "method
        # is None" would leave the reader hunting through the engine.
        with self.assertRaises(ESCPosError) as context:
            self.render_qr(None)

        self.assertIn("CapabilityResolver", str(context.exception))

    def test_unsupported_method_message_lists_supported_ones(self):
        # If a caller asks for a method the backend cannot produce
        # (e.g. "raster", which is not implemented in this backend
        # yet), the message must list both the offending value and the
        # ones that ARE supported. Otherwise the caller has to read
        # the source to know what to change.
        with self.assertRaises(ESCPosError) as context:
            self.render_qr("raster")

        message = str(context.exception)
        self.assertIn("raster", message)
        self.assertIn("native", message)

    def test_native_method_still_works(self):
        # The happy path. If this fails, nothing else matters; the
        # error-message tests above are only meaningful if the good
        # case works. The assertion looks for the GS ( k ... 31 50 30
        # sequence that stores QR data (0x31 0x50 0x30 = '1' 'P' '0').
        self.assertIn(bytes([0x31, 0x50, 0x30]), self.render_qr("native"))


if __name__ == "__main__":
    unittest.main()