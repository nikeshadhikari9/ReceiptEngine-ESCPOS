# ReceiptEngine-ESCPOS

ReceiptEngine-ESCPOS is a Python engine for describing receipts, adapting their layout to a printer profile, encoding them as ESC/POS bytes, and sending those bytes through a transport.

The receipt description is separate from the printer commands. You can build one `ReceiptIR` and lay it out for different printer profiles without putting ESC/POS bytes into your application code.

![Receipt engine flow](documentation/Flow_diagram.png)

## Quick start

### Requirements

- Python 3.12 or newer.
- The packages listed in `requirements.txt` (Pillow and Segno are used for the PNG preview).

From the repository root, create an environment and install the dependencies:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On macOS or Linux:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Run the sample capture workflow:

```powershell
.\.venv\Scripts\python.exe main.py
```

Or, on macOS/Linux:

```sh
.venv/bin/python main.py
```

`main.py` loads [`src/tools/ReceiptData.json`](src/tools/ReceiptData.json), builds the sample receipt, and saves:

- `printed_receipt/receipts_bin/receipt.bin` — generated ESC/POS bytes
- `printed_receipt/receipts_image/receipt.png` — a printer-width PNG preview

The sample uses a recording transport: it does **not** connect to or print on a physical printer. Running it again overwrites these output files.

The PNG is rendered from the laid-out receipt plan, not decoded from `receipt.bin`. Its width and margins come from the printer profile; font rendering is an approximation of the physical printer.

## Send a receipt to a network printer

Applications can build a receipt with the classes in `src/ir/receipt.py` and submit it through `ReceiptPrinter`. Run your application from the repository root with `src` on `PYTHONPATH`, so imports such as `ir.receipt` and `printer.receipt_printer` resolve.

```powershell
$env:PYTHONPATH = "src"
python my_app.py
```

Here is a minimal example for a printer that accepts raw ESC/POS over TCP:

```python
from ir.receipt import (
    ColumnsNode,
    CutNode,
    FeedNode,
    QRNode,
    ReceiptColumn,
    ReceiptIR,
    TextNode,
    TextStyle,
)
from printer.printer_profile import load_printer_profile
from printer.receipt_printer import ReceiptPrinter
from printer.transport import NetworkTransport
from printer.transport_config import TransportConfig

profile = load_printer_profile("src/printer/epson_tm_t20iv.json")
transport = NetworkTransport(
    TransportConfig(
        transport_type="network",
        host="192.168.1.50",  # Replace with the printer's IP address.
        port=9100,
        timeout=5,
    )
)

receipt = ReceiptIR(
    nodes=[
        TextNode(
            value="MY SHOP",
            style=TextStyle(alignment="center", bold=True, size="large"),
        ),
        ColumnsNode(
            columns=[
                ReceiptColumn("Momo", width_percent=70),
                ReceiptColumn("Rs. 250", width_percent=30, alignment="right"),
            ]
        ),
        TextNode(value="Scan to visit our website:", style=TextStyle(alignment="center")),
        QRNode(value="https://example.com"),
        FeedNode(lines=3),
        CutNode(mode="full"),
    ]
)

result = ReceiptPrinter(profile, transport).print_receipt(receipt)
print(f"Submitted {result.bytes_sent} bytes to {result.printer_id}")
print(result.warnings)
```

This sends data to the configured printer. Confirm that the printer is reachable at the address and port you configure and that it accepts raw ESC/POS over TCP. A successful result means the transport accepted the bytes; it does not confirm that the printer physically completed the receipt.

For imports from a script in another directory, set `PYTHONPATH` to the absolute path of this repository's `src` directory.

## Build receipt content

A `ReceiptIR` contains an ordered list of nodes. The list order is the order in which the printer receives the content.

| Node | Purpose |
| --- | --- |
| `TextNode` | Print text with left, center, or right alignment; optional bold and normal, large, or double size |
| `ColumnsNode` | Print a row of cells, such as an item and price; widths are relative percentages and text wraps when needed |
| `SeparatorNode` | Print a solid (`-`), dashed (`=`), or dotted (`.`) line |
| `QRNode` | Print a QR code containing the supplied text |
| `FeedNode` | Advance the paper by a number of lines |
| `CutNode` | Request a full or partial cut |

`QRNode.value` is the QR payload. It can be a URL, but the engine does not open or fetch that URL; the printer encodes the supplied value into a QR code.

`ReceiptIR.version` and `ReceiptIR.metadata` are available for application use but are not currently interpreted by the print pipeline. The optional `section` on a node is also application-defined.

### Validation and text support

The layout stage validates receipts before processing them. It rejects invalid node types and styles, non-positive column widths, invalid QR sizes, invalid feed counts, and printer control characters in text. A newline is allowed and becomes a line break.

The text encoder uses the code pages listed in the printer profile. If the profile has no code pages, only ASCII text can be printed. If none of the configured pages can encode a character, the engine raises `TextEncodingError`; the `unicode_raster_fallback` profile setting is reserved and is not implemented. QR payloads are handled separately and encoded as UTF-8.

## Printer profiles

Profiles are JSON descriptions loaded with `load_printer_profile()`. They provide:

- Printer identity and media dimensions
- Printable dot width, character columns, and margins
- Printer capabilities, such as native QR and cutting
- Text code pages and their ESC/POS page IDs
- A descriptive list of supported transport types

The example [`epson_tm_t20iv.json`](src/printer/epson_tm_t20iv.json) describes 80 mm paper, 512 printable dots, 42 character columns, zero margins, native QR support, and cutting. Use a profile that reflects the actual printer; its width and margins affect wrapping and the PNG preview.

The sample profile's `supported_transports` list is descriptive and is not checked against the transport at runtime. It currently lists USB and serial, but this repository only implements `NetworkTransport`. USB and serial configuration types exist, but there are no corresponding transport implementations.

### Current implementation limits

- The built-in ESC/POS backend supports **native QR commands only**. Although profiles can describe raster capability, raster QR printing is not implemented; a printer that needs raster-only QR will fail capability resolution.
- Barcode capability can be described in a profile, but there is no barcode receipt node or backend operation yet.
- The PNG preview uses Pillow for text and layout and Segno to draw QR codes. It is a visual approximation, not a byte-accurate emulator.

## Receipt JSON for the sample workflow

The sample capture utility uses [`ReceiptData.json`](src/tools/ReceiptData.json). Its format is validated by `load_receipt_data()` in `src/tools/receipt_data.py`:

- Required top-level fields: `receiptid`, `header`, `body`, `footer`, and `qr`.
- `header` and `footer` have fixed required keys, each containing text.
- `body` contains paired item and price fields named `row1col1`, `row1col2`, `row2col1`, `row2col2`, and so on. Row numbers must start at 1 and be sequential.
- `qr` is the text to encode in the QR code; it may be a URL.

Missing or unknown fields, incomplete item rows, empty IDs or QR payloads, and non-text values raise `InvalidReceiptDataError`. The date, price, and other values are printed as text; they are not parsed or calculated.

`src/tools/capture.py` maps this fixed JSON structure into a receipt: item and price columns use a 70/30 split, followed by the footer, QR code, paper feed, and cut. For a different receipt design, construct a `ReceiptIR` directly in your application.

## How the pipeline works

1. **Receipt data** — the application creates a `ReceiptIR`; validation checks its structure and values.
2. **Printer profile** — describes printer width, margins, capabilities, and code pages.
3. **Layout engine** — wraps text, allocates integer column widths, and creates a printer-specific `RenderPlan`.
4. **Capability resolver** — checks required hardware features and chooses a method the printer and backend both support.
5. **ESC/POS backend** — encodes the resolved plan as bytes.
6. **Transport** — submits the bytes to the printer. The included `NetworkTransport` opens a TCP connection for each receipt.

`ReceiptPrinter.print_receipt()` orchestrates these stages and returns a `PrintResult` containing the printer ID, number of bytes accepted by the transport, and any capability warnings.

## Project layout

```text
main.py                         Sample capture entry point
requirements.txt                Pillow and Segno dependencies
documentation/Flow_diagram.png  Pipeline diagram
src/
  errors.py                     Shared engine error types
  ir/
    receipt.py                  Printer-independent receipt nodes
    validation.py               Receipt validation
  compiler/
    layout_engine.py            Printer-specific layout
    render_plan.py              Intermediate print operations
    capability_resolver.py      Hardware/backend capability checks
    text_encoder.py             Printer code-page encoding
    escpos_backend.py           ESC/POS byte generation
  printer/
    printer_profile.py          Profile models and JSON loading
    receipt_printer.py          Pipeline orchestrator
    transport_config.py         Transport settings
    transport.py                TCP network transport
    epson_tm_t20iv.json          Example printer profile
  tools/
    ReceiptData.json            Sample receipt content
    receipt_data.py             JSON validation and loading
    receipt_image.py            PNG preview renderer
    capture.py                  Sample receipt capture workflow
  tests/                        Unit tests
printed_receipt/                Generated .bin and .png outputs
```

## Errors

Engine-specific exceptions inherit from `ReceiptEngineError`. Common examples include:

- `InvalidReceiptError` — malformed `ReceiptIR`
- `InvalidReceiptDataError` — invalid sample receipt JSON
- `InvalidProfileError` — invalid printer profile
- `LayoutError` — receipt cannot be laid out for the selected profile
- `CapabilityError` — requested operation is unavailable
- `TextEncodingError` / `BackendError` — text or ESC/POS encoding failed
- `TransportError` — network delivery failed

Catch `ReceiptEngineError` to handle engine failures generally, or catch a specific subclass when the application can respond differently.

## Run the tests

From the repository root:

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest discover -s src/tests -t src -v
```

On macOS or Linux:

```sh
PYTHONPATH=src .venv/bin/python -m unittest discover -s src/tests -t src -v
```

The suite covers receipt and profile validation, layout and wrapping, code-page encoding, QR capability selection, ESC/POS commands, PNG generation, the print orchestrator, and transport behavior.
