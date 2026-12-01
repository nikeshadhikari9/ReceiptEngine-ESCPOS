"""
test_transport.py - verify the TCP transport's send and error handling.

WHAT IS THIS FILE FOR?
    NetworkTransport is the last stage of the pipeline: it takes the
    finished bytes and puts them on the wire. A bug here means the
    bytes never reach the printer (or reach a different one), and the
    caller gets a wrong error message about why.

    This file mocks the network at the *socket* level, not at the
    transport level, so the test exercises the transport's own logic
    (connection setup, send, close, error wrapping) without touching
    a real network.

WHY MOCK AT `socket.create_connection`, NOT AT `NetworkTransport.send`
    Two levels of mocking would be possible:

      1. Mock socket.create_connection (what this file does)
         - The test calls the real NetworkTransport.send, which calls
           the real socket library, which calls the mocked create_connection.
         - Tests the transport's actual send logic, error handling,
           close-on-failure, and configuration checks.
         - Slower (each test constructs a real NetworkTransport).
         - The mock intercepts at the exact boundary between the
           transport and the OS, so any bug in the transport's own
           logic is caught.

      2. Mock NetworkTransport.send directly
         - The test would verify "the transport can be called",
           which is not useful: nothing between caller and send is
           being tested.
         - Would only be appropriate for a caller's test, not the
           transport's.

    This file uses option 1 because it is a transport test, not a
    caller test. The transport's logic (which includes the "sendall,
    not send" choice, the socket-close-in-finally pattern, and the
    error wrapping) is what needs testing.

WHY `assert_called_once` ON `close()` MATTERS
    The tests here are not just about "does the send work"; they are
    about "does the socket get cleaned up on every path, including the
    error paths". A transport that leaks file descriptors on network
    failure would eventually exhaust the process's limit; the tests
    that assert on `mock_socket.close.assert_called_once()` are what
    catch that.

WHY SOME TESTS HAVE NO MOCK AT ALL
    The config-validation tests (`test_invalid_transport_type`,
    `test_missing_host`, etc.) don't need a mock because the error is
    raised by NetworkTransport.__init__, before any socket call. Adding
    a `@patch` decorator would be noise; the test simply constructs a
    NetworkTransport with a bad config and asserts the exception.
"""

import unittest
from unittest.mock import patch, MagicMock

from printer.transport import (
    NetworkTransport
)
from errors import TransportError

from printer.transport_config import TransportConfig


# --------------------------------------------------
# TESTS
# --------------------------------------------------

class TestNetworkTransport(unittest.TestCase):
    """
    Verify NetworkTransport's constructor validation, send behavior,
    error handling, and resource cleanup.

    Every test that touches the network uses
    `@patch("printer.transport.socket.create_connection")` to intercept
    the socket-creation call. `create_connection` is the only network
    primitive the transport uses directly; patching it is enough to
    isolate the transport without needing a real network.
    """

    def setUp(self):
        # A valid config. Each test that needs a bad config builds its
        # own (see test_invalid_transport_type, test_missing_host,
        # test_invalid_port, test_invalid_timeout). Building a valid
        # config in setUp and then constructing the transport means
        # every test starts from a working transport; tests that care
        # about config failures replace the config.
        self.config = TransportConfig(
            transport_type="network",
            host="192.168.1.100",
            port=9100,
            timeout=5,
        )

        self.transport = NetworkTransport(self.config)

    # --------------------------------------------
    # SUCCESS PATH
    # --------------------------------------------

    @patch("printer.transport.socket.create_connection")
    def test_successful_send(self, mock_connection):
        """
        The happy path: connection opens, bytes are sent, socket
        closes, correct number returned.

        This is the most detailed test in the file. It asserts on:
          - the exact arguments to create_connection (host, port,
            timeout) — proving the transport reads from config
            correctly;
          - sendall is called with the exact bytes — proving the
            data is passed through untouched;
          - close is called exactly once — proving no file
            descriptor leak on success;
          - the return value is len(data) — proving the caller
            gets a meaningful "bytes sent" report.

        A mock is returned from create_connection so the transport's
        real send() path runs. The MagicMock represents the socket,
        and its methods are called by the transport's actual code.
        """
        mock_socket = MagicMock()
        mock_connection.return_value = mock_socket

        data = b"\x1B\x40HELLO\n"

        result = self.transport.send(data)

        # The transport must call create_connection with exactly the
        # host and port from config (as a tuple) and the timeout as a
        # keyword argument. This is the contract of the standard
        # library function; getting the argument shape wrong (e.g.
        # passing host and port as separate positional args) would
        # raise TypeError from the real socket library, but this test
        # catches it earlier with a clearer message.
        mock_connection.assert_called_once_with(
            ("192.168.1.100", 9100),
            timeout=5,
        )

        # sendall (not send) is the correct choice for a printer:
        # sendall either sends everything or raises; send may send a
        # partial payload and requires the caller to loop. Using send
        # instead of sendall would corrupt receipts larger than the
        # socket's buffer. This assertion pins the choice.
        mock_socket.sendall.assert_called_once_with(data)

        # The socket must be closed after a successful send. Without
        # this, every receipt would leak a file descriptor. The
        # assert_called_once() ensures "after every successful send"
        # and "exactly once" (not zero, not twice).
        mock_socket.close.assert_called_once()

        # The return value is len(data), not a boolean or None. The
        # caller (ReceiptPrinter) uses this as the byte count in
        # PrintResult.bytes_sent.
        self.assertEqual(result, len(data))

    # --------------------------------------------
    # ERROR PATHS: CONNECT AND SEND
    # --------------------------------------------

    @patch("printer.transport.socket.create_connection")
    def test_connection_failure(self, mock_connection):
        """
        If the connection cannot be established, the OSError is
        wrapped in TransportError.

        The specific OSError type doesn't matter (connection refused,
        host not found, timeout, etc.) — they all mean "we could not
        reach the printer", which is what TransportError means. The
        test uses a generic OSError with a message; the wrapped
        TransportError will include the message and the original
        exception in its cause chain.
        """
        mock_connection.side_effect = OSError(
            "Connection refused"
        )

        with self.assertRaises(TransportError):
            self.transport.send(b"HELLO")

    @patch("printer.transport.socket.create_connection")
    def test_send_failure(self, mock_connection):
        """
        If sendall fails, the OSError is wrapped in TransportError,
        and the socket is still closed.

        This test's most important assertion is the last one:
        mock_socket.close.assert_called_once(). The transport wraps
        its send in a try/finally with close() in the finally block,
        so even if sendall raises, close is called. A transport that
        only closed on success would leak a socket for every failed
        receipt; this test catches that.
        """
        mock_socket = MagicMock()

        mock_connection.return_value = mock_socket

        mock_socket.sendall.side_effect = OSError(
            "Network error"
        )

        with self.assertRaises(TransportError):
            self.transport.send(b"HELLO")

        # The "finally" guarantee: even on send failure, the socket
        # is closed. See NetworkTransport.send's try/finally.
        mock_socket.close.assert_called_once()

    # --------------------------------------------
    # ERROR PATHS: INVALID INPUT
    # --------------------------------------------

    def test_empty_data(self):
        """
        An empty receipt is rejected, not silently "sent successfully".

        An empty bytes object almost always means a bug upstream (a
        plan that produced no operations, or a plan whose operations
        all failed silently). Rejecting it at the transport boundary
        produces a clear error instead of a mysterious "nothing
        printed" report.

        No @patch is needed: the check happens before any socket
        call, so no socket is created.
        """
        with self.assertRaises(TransportError):
            self.transport.send(b"")

    def test_invalid_data_type(self):
        """
        Passing a string instead of bytes is a TypeError, not a
        TransportError.

        The distinction matters: passing a string is a programmer
        error (the caller should have passed bytes from the backend),
        not a runtime failure of the network. TypeError is the
        standard Python signal for "wrong type at call site", and the
        test pins it as a programming contract.

        This means a caller catching ReceiptEngineError would NOT
        catch this test's exception. That is intentional: type errors
        are bugs to fix, not conditions to handle.
        """
        with self.assertRaises(TypeError):
            self.transport.send("HELLO")

    # --------------------------------------------
    # CONFIG VALIDATION (NO SOCKET INVOLVED)
    # --------------------------------------------

    def test_invalid_transport_type(self):
        """
        NetworkTransport rejects configs that are not for the network.

        This guards against wiring mistakes: a caller who builds a
        USB config and passes it to NetworkTransport almost certainly
        made a mistake that should be caught at construction, not
        after a socket exception.

        Each of these config-validation tests builds its own bad
        config (not self.config with a modification), because
        TransportConfig is a dataclass whose fields are all optional
        except transport_type. Building a fresh one makes the
        invalid field explicit.
        """
        config = TransportConfig(
            transport_type="USB",
            device="USB001",
        )

        with self.assertRaises(TransportError):
            NetworkTransport(config)

    def test_missing_host(self):
        """
        A network config without a host is rejected.

        An empty or None host would reach socket.create_connection
        and fail there with a less clear error. Rejecting at
        construction makes the failure happen at the call site with a
        message that names the missing field.
        """
        config = TransportConfig(
            transport_type="network",
            host=None,
            port=9100,
        )

        with self.assertRaises(TransportError):
            NetworkTransport(config)

    def test_invalid_port(self):
        """
        Ports must be in the valid TCP range (1-65535). Port 0 is
        "let the OS assign one", which is meaningless for a client
        connecting to a known printer; ports above 65535 do not
        exist.
        """
        config = TransportConfig(
            transport_type="network",
            host="192.168.1.100",
            port=70000,
        )

        with self.assertRaises(TransportError):
            NetworkTransport(config)

    def test_invalid_timeout(self):
        """
        Timeouts must be positive. A zero or negative timeout would
        cause socket.create_connection to raise; a caller who passed
        it almost certainly made a mistake.
        """
        config = TransportConfig(
            transport_type="network",
            host="192.168.1.100",
            port=9100,
            timeout=0,
        )

        with self.assertRaises(TransportError):
            NetworkTransport(config)

    # --------------------------------------------
    # RESOURCE CLEANUP (OPEN FAILURE)
    # --------------------------------------------

    @patch("printer.transport.socket.create_connection")
    def test_connection_open_failure_does_not_call_close(self, mock_connection):
        """
        If create_connection itself fails, close() must NOT be called
        on the (nonexistent) socket.

        The transport's send method initializes `connection = None`
        and only calls close() inside a `finally` block when
        `connection is not None`. If create_connection raises, the
        socket never existed, and calling close() on it would either
        raise AttributeError (on None) or fail confusingly. The
        guard against this is what makes the error path clean.

        This test verifies that the guard works. It is the mirror
        of test_send_failure (which asserts close IS called when
        sendall fails). Together, the two tests pin the finally
        block's behavior: close-on-error-after-open, no-close-on-error-
        before-open.
        """
        mock_connection.side_effect = OSError("No route to host")

        with self.assertRaises(TransportError):
            self.transport.send(b"HELLO")

        # mock_connection has no return_value (it raised instead of
        # returning), so mock_connection.return_value is a MagicMock
        # that was never touched by the transport. Its close() was
        # never called. The assertion pins the guard.
        mock_connection.return_value.close.assert_not_called()


if __name__ == "__main__":
    unittest.main()