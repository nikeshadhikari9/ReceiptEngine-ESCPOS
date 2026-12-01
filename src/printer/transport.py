"""
transport.py - send a finished ESC/POS byte stream to a network printer.

WHAT IS THIS FILE FOR?
    This is the last stage of the pipeline: taking the `bytes` object
    produced by the backend and putting it on the wire. Everything
    before this works in memory; this file is where the bytes leave
    the process.

    Today the only concrete transport is NetworkTransport, which opens
    a TCP connection to a printer (typically on port 9100) and writes
    the bytes. Future transports (USB, serial) would live in sibling
    modules and implement the same interface::

        class SomeTransport:
            def send(self, data: bytes) -> int: ...

    That is the whole interface. No base class, no Protocol, just a
    method. This is deliberate: transports are duck-typed so that a
    test can pass any object with a `send` method, and a future
    transport does not need to import anything from this file.

WHERE DOES IT FIT?
    ReceiptIR
        -> LayoutEngine
        -> RenderPlan
        -> CapabilityResolver
        -> ESCPosBackend
        -> bytes
        -> NetworkTransport (this file)         <- you are here
        -> TCP socket, to the printer

    ReceiptPrinter.print_receipt() calls `transport.send(printer_data)`
    as its final step, and returns the result to its own caller.

HOW DO I USE IT?
    Build one transport per printer (or per host:port, if multiple
    printers share a host)::

        from printer.transport import NetworkTransport
        from printer.transport_config import TransportConfig

        transport = NetworkTransport(TransportConfig(
            transport_type="network",
            host="192.168.1.100",
            port=9100,
            timeout=5,
        ))

    Then pass it to ReceiptPrinter::

        printer = ReceiptPrinter(profile, transport)

    The transport itself is not usually called directly; it is invoked
    through ReceiptPrinter.

IMPORTANT: "SENT" DOES NOT MEAN "PRINTED".
    `send()` returns when the bytes have been handed to the operating
    system's TCP stack. The printer may still be printing, may have
    run out of paper, or may have rejected the bytes silently. There is
    no protocol-level acknowledgement for raw ESC/POS over TCP. If you
    need to know whether the paper actually moved, you must query the
    printer's status separately (using ESC/POS status commands like
    DLE EOT) — outside the scope of this file.

IMPORTANT: A NEW CONNECTION IS OPENED FOR EVERY RECEIPT.
    This is simple and predictable: each `send()` call is independent,
    there is no state between calls, and the transport can be shared
    between threads as long as the operating system handles concurrent
    `connect()` calls. The cost is a full TCP handshake (typically
    1-10 ms on a LAN) per receipt. For a busy point-of-sale printer,
    this is negligible; for a receipt-per-second workload, a persistent
    connection would be worth adding.
"""

import socket

from printer.transport_config import TransportConfig

from errors import TransportError


class NetworkTransport:
    """
    Send bytes to a printer over TCP.

    Standard TCP socket. One connection per `send()` call. Stateless:
    the transport holds only the config, not any connection or buffer.
    Safe to share between threads (subject to the OS's behaviour on
    concurrent connects; see the file-level "IMPORTANT" note).
    """

    def __init__(self, config: TransportConfig):
        """
        Validate the config and prepare the transport.

        Validation happens here, not in TransportConfig, because each
        transport has different requirements. NetworkTransport needs a
        host and a port; USBTransport would need a device path; the
        shared TransportConfig has all three as Optional and lets the
        transport pick.

        Args:
            config: a TransportConfig whose transport_type is
                "network", with a non-empty host, a valid port, and
                a positive timeout.

        Raises:
            TransportError: if any of the network requirements is not
                met. Called at construction time so a misconfigured
                transport never reaches the pipeline.
        """

        self.config = config

        # Guard against wiring the wrong transport to a config: a
        # caller who passes a USB config to NetworkTransport almost
        # certainly made a mistake that should be caught here, not
        # after a socket exception.
        if config.transport_type != "network":
            raise TransportError(
                "NetworkTransport requires transport_type='network'."
            )

        # host must be non-empty. An empty string would reach
        # socket.create_connection() and fail there with a less clear
        # error; the check here is purely for clarity.
        if not config.host:
            raise TransportError(
                "Printer host address is required."
            )

        # Port must be in the valid TCP range. Port 0 is a request to
        # the OS to assign an ephemeral port, which is useless for a
        # client connecting to a known printer. Ports > 65535 do not
        # exist.
        if config.port is None or not 1 <= config.port <= 65535:
            raise TransportError(
                "Printer port must be between 1 and 65535."
            )

        # A zero or negative timeout means socket.create_connection
        # would immediately raise; a silent 0 is almost always a
        # configuration mistake.
        if config.timeout <= 0:
            raise TransportError(
                "Connection timeout must be greater than zero."
            )

    def send(self, data: bytes) -> int:
        """
        Send raw bytes to a network printer.

        Returns the number of bytes submitted successfully.
        This does not confirm that the printer physically printed them.

        Args:
            data: the complete ESC/POS byte stream for one receipt.
                Must be non-empty `bytes`. Passing an empty byte string
                is treated as an error, because an empty "send" usually
                indicates a bug in the calling pipeline (a plan that
                produced zero bytes).

        Returns:
            The number of bytes sent. For a successful call this is
            `len(data)`; a future transport with partial-send semantics
            could return less, though `NetworkTransport` uses
            `sendall` and never returns less than requested.

        Raises:
            TypeError: `data` is not a bytes object. This is
                programmer error, not a runtime condition, so it
                raises TypeError (not TransportError) to make the
                distinction clear.
            TransportError: the connection failed, or the send failed.
                The original `OSError` is available via `__cause__`.
        """

        # bytes, not str: transports deal in bytes. A str here would
        # mean the caller bypassed the backend and passed something
        # else; failing fast is better than encoding it implicitly.
        if not isinstance(data, bytes):
            raise TypeError("Printer data must be bytes.")

        # Empty data: an empty receipt is almost always a pipeline bug,
        # not an intentional "send nothing". Rejecting it gives a clear
        # error at the transport boundary rather than leaving the
        # caller to discover that nothing printed.
        if not data:
            raise TransportError(
                "Cannot send an empty receipt."
            )

        # Initialized to None so that the finally block can tell
        # whether connection succeeded. If create_connection raises,
        # `connection` stays None and we skip the close (which would
        # fail on None).
        connection = None

        try:
            # socket.create_connection is a convenience wrapper:
            # it resolves the host, tries each address returned by
            # getaddrinfo in order, and returns the first socket that
            # connects. timeout applies to the *connection* attempt
            # only, not to the subsequent send. For a printer on a
            # LAN, connect completes in milliseconds, so this is fine;
            # if you ever send very large receipts over a slow link,
            # you would want to also call connection.settimeout() for
            # the send phase.
            connection = socket.create_connection(
                (self.config.host, self.config.port),
                timeout=self.config.timeout,
            )

            # sendall, NOT send. `send` may send fewer bytes than
            # requested (partial send) and the caller would have to
            # loop. `sendall` handles that internally and either sends
            # everything or raises. For a printer that has no way to
            # accept a partial receipt, sendall is the correct choice.
            connection.sendall(data)

            # Return the count. Because sendall guarantees full
            # delivery or an exception, this is always len(data) here.
            # A future transport with different semantics might return
            # something else.
            return len(data)

        except OSError as error:
            # OSError is the base class for:
            #   - socket.timeout (which is a subclass in Python 3.10+)
            #   - ConnectionRefusedError
            #   - ConnectionResetError
            #   - socket.gaierror (from getaddrinfo)
            #   - OSError from sendall when the connection breaks
            # All of them mean "we could not deliver the bytes", which
            # is what TransportError means. `from error` preserves the
            # original exception in the cause chain, so a caller who
            # needs to inspect the underlying error can do so via
            # `__cause__`.
            raise TransportError(
                f"Failed to send data to printer "
                f"{self.config.host}:{self.config.port}: {error}"
            ) from error

        finally:
            # Close the socket on every exit path, including the
            # exception paths. Without this, a network failure would
            # leave the socket open, and eventually exhaust the
            # process's file descriptor limit.
            #
            # The `if connection is not None` guard is essential:
            # when create_connection itself raises, `connection` is
            # still None, and calling close() on None would raise
            # AttributeError, masking the real error from above.
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    # close() can raise if the socket was already
                    # closed or if the OS refuses to close it. We are
                    # already leaving the function (either through
                    # the return or through the raise); a failure to
                    # close is not worth masking that. Swallow it.
                    pass