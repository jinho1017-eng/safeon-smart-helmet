# Helmet firmware (ESP32 Dev Module, Bluetooth Classic SPP)

Two identical helmets, two identities. The sampling, FIFO, SPP sender task and
pair-reset logic are the same code; only the unit number differs.

| Sketch folder        | `HELMET_UNIT` | JSON `helmet_id` | Bluetooth name |
|----------------------|---------------|------------------|----------------|
| `Helmet_Node/`       | 1             | `H-001`          | `HELMET-001`   |
| `Helmet_Node_002/`   | 2             | `H-002`          | `HELMET-002`   |

## Upload

1. Open `Helmet_Node/Helmet_Node.ino` for helmet 1 or `Helmet_Node_002/Helmet_Node_002.ino`
   for helmet 2 in the Arduino IDE (board: **ESP32 Dev Module**).
2. Upload each sketch to its own board. Never upload the same sketch to both boards:
   the server ignores frames whose `helmet_id` does not match the port's unit, so two
   boards with the same identity cannot both be monitored.
3. The serial boot log prints `[BT] READY name=HELMET-00x helmet_id=H-00x` so you can
   confirm which identity a board carries without opening the sketch.

`Helmet_Node_002.ino` is a verbatim copy of `Helmet_Node.ino` except for the line
`#define HELMET_UNIT 2`. Keep them in sync: `tests/test_fleet_firmware.py` fails when the
two files differ anywhere else. A single-file build is also possible by passing
`-DHELMET_UNIT=2` to the compiler (for example with `arduino-cli --build-property
"build.extra_flags=-DHELMET_UNIT=2"`); the `#ifndef` guard then selects the identity.

## Pairing on Windows

Pair `HELMET-001` and `HELMET-002` separately in Windows Bluetooth settings. Each pairing
creates an **outgoing** COM port named after the device; the server restores each
helmet's own saved port and may auto-match only the outgoing port whose registered name
equals that helmet's Bluetooth name. A port already assigned to one helmet is refused
(HTTP 409) for the other. To reset pairing on a board: while it is running, hold BOOT for
3 seconds and release (do not hold BOOT during power-on).
