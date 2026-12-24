# FPGA Activity Stretcher (Shrike-Fi SLG47910)

Optional 200 ms LED activity pulse stretcher for the **Vicharak Shrike-Fi** onboard FPGA (**Renesas ForgeFPGA SLG47910**, 1,120 LUTs).

PERCH runs completely without an FPGA bitstream — the 802.11 Wi-Fi capture path stays on the ESP32-S3 and never enters the FPGA fabric. When enabled, `fpga/activity_stretcher.v` captures asynchronous rising-edge strobes from the ESP32-S3 (`ESP32 GPIO14`) through a 2-FF synchronizer and stretches them to a clean **200 ms** pulse (`10,000,000` cycles at **50 MHz**) on the onboard FPGA user LED (`FPGA GPIO16`).

---

## Hardware Pinout & Jumper Contract

### Module Signals & User Jumper

| Signal | Direction | Connection / Binding | Notes |
|---|---|---|---|
| `clk` | `input` | SLG47910 internal **50 MHz OSC** | Matches default `CLK_HZ = 50_000_000` |
| `rst_n` | `input` | Internal `OSC_READY` / `POR` / `1'b1` | Active-low async reset; **must not** be left floating or tied `0` (or `led` stays off) |
| `activity` | `input` | Chosen free 3.3 V FPGA header GPIO pin ← jumper from **`ESP32 GPIO14`** (`PERCH_FPGA_STROBE_PIN`) | Enable **internal pull-down** in Go Configure; verify free pin on [Shrike Pinouts](https://vicharak-in.github.io/shrike/shrike_pinouts.html) |
| `led` | `output` | **`FPGA GPIO16`** (onboard FPGA user LED) | Active-high, 3.3 V push-pull output |

### Reserved Shrike-Fi Internal SPI2 Config Bus (Do Not Repurpose)

The ESP32-S3 and SLG47910 share an internal SPI2 configuration bus on `GPIO8..13`. Leave these pins untouched in both your FPGA I/O assignments and PERCH firmware:

| ESP32-S3 Pin | FPGA Config Function | Notes |
|---|---|---|
| `GPIO8` | `PWR` | FPGA power control — **reserved** |
| `GPIO9` | `EN` | FPGA enable — **reserved** |
| `GPIO10` | `SS` | SPI2 chip select — **reserved** |
| `GPIO11` | `MOSI` | SPI2 data out — **reserved** |
| `GPIO12` | `SCLK` | SPI2 clock — **reserved** |
| `GPIO13` | `MISO` / `CONFIG` | SPI2 data in / config — **reserved** |

**Pin distinction:**
- **`ESP32 GPIO14`** (`PERCH_FPGA_STROBE_PIN`) is a user header GPIO routed by your physical jumper to a free 3.3 V FPGA input pin — it is completely separate from `GPIO8..13`.
- **`ESP32 GPIO21`** (`PERCH_LED_PIN`) drives the separate **MCU user LED** directly on the ESP32-S3, independent of `FPGA GPIO16`.

---

## Renesas Go Configure Build Guide (SLG47910)

This repository does not check in binary bitstreams. Build the `.bin` using **Renesas Go Configure Software Hub**:

1. **Create project:** Open **Go Configure Software Hub**, start a new design targeting **SLG47910** with 3.3 V `VDDIO`.
2. **Import RTL:** Open the **FPGA Editor** and add `fpga/activity_stretcher.v`. Keep the default parameters (`CLK_HZ = 50_000_000`, `STRETCH_MS = 200`) unless you intentionally select a different oscillator frequency.
   - Module contract:
     ```verilog
     module activity_stretcher #(
         parameter integer CLK_HZ     = 50_000_000,
         parameter integer STRETCH_MS = 200
     ) (
         input  wire clk,
         input  wire rst_n,
         input  wire activity,
         output reg  led
     );
     ```
3. **Configure the 50 MHz internal oscillator (`OSC`):** Enable the SLG47910 high-speed internal oscillator at **50 MHz** and connect its clock output to `clk`.
4. **Tie `rst_n` safely:** Connect `rst_n` to `OSC_READY` / internal `POR` (or tie to `1'b1` if using power-on reset only). **Never leave `rst_n` floating or tied `0`**, as `!rst_n` asynchronously forces `led` to `0`.
5. **Map I/O pins (I/O Planner):**
   - Bind `led` to **`FPGA GPIO16`** as a 3.3 V active-high **push-pull output**.
   - Bind `activity` to the free 3.3 V FPGA header GPIO pin you jumpered to **`ESP32 GPIO14`**, configured as a 3.3 V digital input with **internal pull-down enabled** (prevents floating CMOS noise from triggering false blinks when the jumper is unplugged or `PERCH_FPGA_STROBE` is disabled).
   - Keep the internal SPI2 config pins (`PWR`, `EN`, `SS`, `MOSI`, `SCLK`, `MISO`) reserved for configuration.
6. **Synthesize & export `.bin`:** Run synthesis / bitstream generation, confirm zero errors, and export the raw **`.bin`** bitstream file.

---

## Flashing with ShrikeFlash (External Workflow)

PERCH firmware (`firmware/Perch/Perch.ino` and `firmware/main/perch_main.c`) deliberately does **not** embed `ShrikeFlash` or touch `GPIO8..13` (`SPI2`). Keeping bitstream loading external keeps PERCH lean and avoids any SPI2 bus contention during Wi-Fi promiscuous capture.

1. **Flash the bitstream via external `ShrikeFlash`:**
   - Use Vicharak's [`ShrikeFlash`](https://github.com/vicharak-in/shrike_flash) library/loader in a separate flasher sketch with your exported `.bin` placed in LittleFS `data/`.
   - Initialize `ShrikeFlash` with the **Shrike-Fi ESP32-S3** SPI2 pinout (`PWR=8`, `EN=9`, `SS=10`, `MOSI=11`, `SCLK=12`, `MISO=13`) — do not use RP2040 (`Shrike-Lite`) default pins.
2. **Volatile SRAM vs. persistence caveat:**
   - The SLG47910 configuration SRAM is **volatile** and clears on full power removal unless programmed into non-volatile memory/OTP (or reloaded on power-up).
   - If using volatile SRAM loading during a bench session, keep board power continuous while flashing `Perch.ino` over USB afterward; if power is cycled, re-run the `ShrikeFlash` loader before running PERCH.
3. **Upload PERCH & connect jumper:**
   - Flash `firmware/Perch/Perch.ino` (or the ESP-IDF image in `firmware/`). Because PERCH never initializes or drives `GPIO8..13`, there is **no runtime SPI2 conflict** with the running FPGA fabric.
   - Connect a physical jumper from **`ESP32 GPIO14`** to your chosen **`activity`** FPGA header pin.

---

## Expected LED Behavior & Firmware Integration

### Firmware Configuration (`PERCH_FPGA_STROBE`)

- **Compile-time flag (`PERCH v0.3`):**
  - Arduino / PlatformIO (`firmware/Perch/config.h`): `PERCH_FPGA_STROBE` (`1` by default in v0.3) and `PERCH_FPGA_STROBE_PIN 14`.
  - ESP-IDF (`firmware/main/perch_main.c`): `PERCH_FPGA_STROBE` (`1` by default in v0.3) driving `GPIO14`.
- **Boot handshake (`hello` event):** Firmware reports `"fpga_strobe": true` (or `false`) in the initial `schema: 1` JSONL `hello` message.
- **Runtime toggle:** When compiled with `PERCH_FPGA_STROBE=1`, the host can toggle the strobe at runtime over serial JSONL:
  - `{"cmd":"fpga","enable":true}`
  - `{"cmd":"fpga","enable":false}`

### Visual LED Behavior (`FPGA GPIO16` vs `ESP32 GPIO21`)

- **Idle / disabled (`PERCH_FPGA_STROBE=0` or `{"cmd":"fpga","enable":false}`):** `ESP32 GPIO14` stays `LOW`; `FPGA GPIO16` remains **OFF** (held `LOW` by the pull-down if unplugged).
- **Isolated management frame / burst:** The ESP32-S3 emits a short active-high pulse on `GPIO14`. On the synchronized rising edge (`act_rise`), `activity_stretcher` holds `FPGA GPIO16` **ON for 200 ms** (`10,000,000` clocks at 50 MHz), making brief bursts clearly visible alongside the MCU LED (`ESP32 GPIO21`).
- **Continuous traffic (< 200 ms between strobes):** Each new rising edge re-triggers the countdown back to `STRETCH_CYCLES - 1` with zero off-glitch, keeping `FPGA GPIO16` **solid ON** until 200 ms after the final rising edge.

---

## Simulation Verification (`iverilog` / `vvp`)

`fpga/tb_activity_stretcher.v` is a self-checking testbench that validates:
- Overflow-safe parameter elaboration (`STRETCH_CYCLES = 10_000_000`, `CNT_W = 24`, `HOLD_INIT = 9_999_999` at defaults, plus scaled `20`-cycle, `1`-cycle, and `0`-cycle boundary DUTs)
- Active-low async reset (`rst_n = 0`) and clean release
- Misaligned asynchronous short-pulse capture through the 2-FF synchronizer and exact cycle duration
- Re-triggering both mid-stretch and on the final stretch cycle (`hold == 0` while `led == 1`) with zero off-glitch
- Sustained high `activity` and falling-edge (`1 -> 0`) immunity
- Mid-stretch asynchronous `rst_n = 0` immediate clear

Run from the repository root (emitting `.vvp` to a temporary directory so the working tree stays clean):

**PowerShell (Windows):**
```powershell
$vvp = Join-Path $env:TEMP "perch_tb_activity_stretcher.vvp"
iverilog -g2001 -Wall -t null fpga/activity_stretcher.v
iverilog -Wall -o $vvp fpga/activity_stretcher.v fpga/tb_activity_stretcher.v
vvp $vvp
Remove-Item $vvp -ErrorAction SilentlyContinue
```

**Bash (Linux / macOS):**
```bash
iverilog -g2001 -Wall -t null fpga/activity_stretcher.v
iverilog -Wall -o /tmp/perch_tb_activity_stretcher.vvp fpga/activity_stretcher.v fpga/tb_activity_stretcher.v
vvp /tmp/perch_tb_activity_stretcher.vvp
rm -f /tmp/perch_tb_activity_stretcher.vvp
```

To inspect waveforms, compile with `-DDUMP_VCD` and open the resulting `tb_activity_stretcher.vcd` in GTKWave (remove the `.vcd` file afterward to keep git status clean).
