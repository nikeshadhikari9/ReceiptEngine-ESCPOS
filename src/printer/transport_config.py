"""
transport_config.py - where a transport should connect.

WHAT IS THIS FILE FOR?
    A transport (NetworkTransport, USBTransport, SerialTransport) needs
    to know WHERE to connect. This file is the shape of that answer: a
    small dataclass that says "connect to this host on this port via
    this protocol".

    It does NOT open the connection, does NOT validate whether the
    connection is possible, and does NOT know which transport will use
    it. It is pure configuration data. Each transport reads the fields
    it cares about and validates them in its own __init__.

WHERE DOES IT FIT?
    The transport config is passed to a transport constructor:

        NetworkTransport(TransportConfig(...))
        USBTransport(TransportConfig(...))
        SerialTransport(TransportConfig(...))

    The config is not part of the receipt pipeline; it is created once
    (usually at application startup) and shared by every
    ReceiptPrinter built from the same transport.

HOW DO I USE IT?
    Network printer::

        from printer.transport import NetworkTransport
        from printer.transport_config import TransportConfig

        config = TransportConfig(
            transport_type="network",
            host="192.168.1.100",
            port=9100,
            timeout=5,
        )
        transport = NetworkTransport(config)

    USB and serial transports (when implemented) will consume the
    `device` field in the same pattern. See IMPORTANT below.

IMPORTANT: THE transport_type FIELD IS A SCHEMA HINT, NOT A GUARANTEE.
    The `Literal["USB", "serial", "network"]` says "these are the three
    transport kinds the engine knows about", but only "network" is
    implemented today. `NetworkTransport.__init__` rejects any config
    whose transport_type is not "network", and there is no USBTransport
    or SerialTransport class yet.

    So in practice, only "network" is usable right now. The field
    exists so that:
      1. PrinterProfile.supported_transports can list "USB" and
         "serial" for a printer that supports them, without the profile
         format having to change when those transports are added.
      2. Adding USBTransport or SerialTransport is a pure addition:
         write the class, read the `device` field, done.
      3. If a caller wires up the wrong transport (NetworkTransport
         with transport_type="USB"), the constructor raises a clear
         error instead of trying to connect to a nonexistent host.

    This is a deliberate "schema ahead of implementation" choice. It
    is not a bug.
"""

from dataclasses import dataclass
from typing import Optional, Literal


@dataclass
class TransportConfig:
    """
    Connection settings for one printer.

    This dataclass is a *hint*, not a validation. Its fields are not
    checked when the config is created; each transport checks the
    subset of fields it needs, in its own __init__. That is why all
    fields except transport_type are Optional: a network config does
    not need a device path, a USB config does not need a host, etc.

    Attributes:
        transport_type: which transport this config is for. One of
            "USB", "serial", "network". Today only "network" has a
            concrete implementation (NetworkTransport).
        device: the device path for USB or serial transports, e.g.
            "/dev/ttyUSB0" on Linux or "COM3" on Windows. Required by
            USB and serial transports when they are implemented;
            unused by the network transport.
        host: the hostname or IP address for the network transport.
            Required by NetworkTransport.
        port: the TCP port for the network transport (usually 9100
            for raw ESC/POS over TCP). Required by NetworkTransport.
        timeout: how long to wait for a connection or response, in
            seconds. Interpreted differently by each transport:
            NetworkTransport uses it as a socket timeout; future
            serial transports might use it as a read timeout.
            Defaults to 5 seconds, which is long enough for a busy
            LAN and short enough that a dead printer fails fast.
    """

    transport_type: Literal["USB", "serial", "network"]

    device: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    timeout: int = 5