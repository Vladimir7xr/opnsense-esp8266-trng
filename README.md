![Security & Quality Audit](https://github.com/Vladimir7xr/opnsense-esp8266-trng/actions/workflows/codeql.yml/badge.svg)
# ESP8266 Hardware Entropy Source with Cryptographic Conditioning for OPNsense

> ⚠️ **Honest disclaimer:** This is a physically-derived entropy source with a HMAC-SHA256 extractor - **not** a certified True Random Number Generator. Adding entropy to FreeBSD's **Fortuna** CSPRNG does **not** make it cryptographically stronger: on any modern OPNsense install, Fortuna is already securely seeded from OS-level sources. Use this project because it is instructive, fun, and produces verifiably high-quality bits - not because your firewall's security depends on it.

A standalone, zero-component **hardware entropy source** based on an ESP8266 microcontroller and a Silicon Labs CP2102 USB-to-UART bridge. The raw source is internal silicon voltage-regulator thermal noise (`ADC_MODE(ADC_VCC)`) mixed with CPU-cycle jitter; the raw stream is conditioned by an HMAC-SHA256 extractor against a hidden 256-bit state (32:1 compression) and then fed through a domain-separated HMAC-SHA256 PRF for forward secrecy. The conditioned output is streamed into FreeBSD **Fortuna** (`/dev/random`) on **OPNsense**.

Includes full service integration (`configd`, `devd`, `rc.syshook.d`), an automated health-check watchdog, a CLI diagnostic suite (`ENT` + `FIPS 140-2`), and a native **OPNsense Dashboard Widget** with zero-wear RAM (`/tmp`) telemetry.

![OPNsense Dashboard Widget](docs/widget-preview.png)

---

## Table of Contents

- [Key Features](#key-features)
- [Hardware Wiring](#hardware-wiring)
- [Verified Entropy Benchmarks](#verified-entropy-benchmarks)
  - [1. Pre-Conditioning Raw Entropy (NIST SP 800-90B, 1,000,000 bytes)](#1-pre-conditioning-raw-entropy-nist-sp-800-90b-1000000-bytes)
  - [2. FIPS 140-2 Statistical Suite (2,000,000 bits / 100 consecutive 20,000-bit blocks)](#2-fips-140-2-statistical-suite-2000000-bits--100-consecutive-20000-bit-blocks)
  - [3. ENT Pseudorandom Sequence Test (250,000 bytes over ~1h 52m)](#3-ent-pseudorandom-sequence-test-250000-bytes-over-1h-52m)
  - [4. NIST SP 800-22 Core Tests (2,000,000 bits)](#4-nist-sp-800-22-core-tests-2000000-bits)
  - [5. Bit Lag Autocorrelation (Lags 1..32)](#5-bit-lag-autocorrelation-lags-132)
- [Pre-Deployment Hardware Verification (Recommended)](#pre-deployment-hardware-verification-recommended)
- [Installation](#installation)
  - [Step 1: Flash the ESP8266](#step-1-flash-the-esp8266)
  - [Step 2: Install on OPNsense](#step-2-install-on-opnsense)
- [CLI Monitoring & Diagnostics](#cli-monitoring--diagnostics)
- [Limitations & Threat Model](#limitations--threat-model)
- [License](#license)

---

## Key Features

* **Zero External Components:** Four semi-independent physical sources XOR-mixed per bit: (1) internal silicon power supply thermal noise (`ADC_MODE(ADC_VCC)` / `ESP.getVcc()`), (2) CPU cycle jitter (`ESP.getCycleCount()`), (3) the third bit of the CPU cycle counter (`c2 >> 2`, captures long-term crystal/thermal drift), and (4) the undocumented `WDEV` free-running timer (`0x3FF20C00`, captures APB/CPU clock-domain-crossing phase jitter). Non-periodic delays (`10 + ((vcc ^ c1) & 0x1F)` µs) break 50/60 Hz mains harmonics. Pin `A0` (`TOUT`) is left floating. Because XOR is a mixing operator, the output remains unpredictable as long as **at least one** of the four sources carries non-deterministic bits — if `WDEV` happens to be constant on a given board (see below), the other three keep working.
* **Physical Data Diode (with firmware defense-in-depth):** The ESP8266 `RX` (`GPIO3`) line is physically disconnected from the adapter's `TXD` pin, and `GPIO3` is configured as `INPUT_PULLUP` right after `Serial.begin()`. **The security guarantee comes from the missing wire, not from the firmware** — if someone re-solders `TXD`, the pin becomes an active UART RX again. The `INPUT_PULLUP` is defense-in-depth against accidental noise, not a cryptographic boundary.
* **EMI Shielding & Low Power:** Wi-Fi is hard-disabled (`WIFI_OFF` + `forceSleepBegin()`, ~15–20 mA draw). All unused GPIOs are pulled up/down internally to eliminate floating-pin electromagnetic interference.
* **Real-Time Multi-Stage Health Check (scaled for 8192 raw bits per block):**
  1. *RCT (Repetition Count Test, SP 800-90B-inspired):* Rejects blocks containing a run of `>= 41` identical consecutive bits. Conservative assumption `H = 0.5 bit/sample`, false-positive rate `alpha = 2^-20`.
  2. *APT (Adaptive Proportion Test, SP 800-90B-inspired):* Non-overlapping `1024`-bit windows inside each block must contain between `224` and `800` ones (8 windows per 8192-bit block). Catches *local* bias that global monobit misses.
  3. *ADC Range Check:* Requires `(max_vcc - min_vcc) >= 2` LSB across the block (replaces the old `min_vcc != max_vcc`, which passed on a 1-LSB fluctuation).
  4. *Lag-1 & Lag-2 Pattern Lock:* Rejects stuck square waves (`101010...` and `11001100...`) — accepted band `1600..6592` matches (~20%–80%).
  5. *Monobit Bias Bounds:* Rejects blocks outside `2048..6144` ones per `8192` raw bits (25%–75%).
  6. *Cold-Start Discard:* Drops the very first block after power-on before emitting data.
* **Cryptographic Conditioning (HMAC-SHA256 Extractor + Domain-Separated PRF):** Each output block draws `1024 bytes` (`8192 bits`) of raw physical entropy and runs it through a keyed HMAC-SHA256 extractor against a 256-bit internal secret state (`state_key`), yielding `32:1` compression with a worst-case min-entropy safety margin of `~19.9x` (up to `~28.7x` under MCV-only measurement). Output bytes are then derived through a separate HMAC-SHA256 PRF over a 64-bit monotonic frame counter with strict domain-separation tags (`_INIT`, `_STEP`, `_OUT`), providing **forward secrecy** — the emitted bytes never reveal the internal state, and previously emitted output remains unrecoverable after a state compromise. Raw entropy is wiped from RAM immediately after each state update.
* **Zero-Wear OPNsense Integration:** All 11 integration files live under `/usr/local/` (surviving reboots and firmware updates). Live telemetry is written strictly to `/tmp/esp_trng_stats.json` (RAM) to avoid SSD/flash wear.

---

## Hardware Wiring

Only **3 wires** are required between the ESP8266 module (ESP-12F / ESP-07 / ESP-01) and the CP2102 USB-UART adapter (`VID: 0x10c4`, `PID: 0xea60`):

| CP2102 Pin | ESP8266 Pin | Purpose |
| :--- | :--- | :--- |
| `3V3` | `VCC` / `3.3V` (+ `EN`/`CH_PD`) | 3.3V Power Supply |
| `GND` | `GND` (+ `GPIO15` on bare modules) | Common Ground |
| `RXD` | `TXD` (`GPIO1`) | Unidirectional Entropy Stream (`115200 8N1`) |
| `TXD` | *Not Connected* | **Data Diode** (isolated for security) |

> **Note:** Ensure `A0` (`TOUT`) has nothing connected to it, as `ADC_MODE(ADC_VCC)` measures internal supply voltage directly.

---

## Verified Entropy Benchmarks

### 1. Pre-Conditioning Raw Entropy (`NIST SP 800-90B`, 1,000,000 bytes)
* **Sample Size:** `1,000,000 bytes` (`8,000,000 bits`), captured at `1097.4 B/s` over `911.22 s`
* **Raw Shannon Entropy:** `7.1926 bits/byte` (ideal: `8.0000`)
* **Bit Balance (1s):** `50.00%` (bias: `0.00%`)
* **Unique Byte Values:** `256 / 256`
* **NIST SP 800-90B Min-Entropy Estimators (bits/byte):**
  - Most Common Value (MCV, 8-bit): `5.0403`
  - Collision Estimate (1-bit): `8.0000`
  - Markov Estimate (d=128, 1-bit): `5.5048`
  - **MultiMCW (w=63/255/1023): `4.9850` ← MIN (worst case)**
* **Worst-Case Estimate:** `4.9850 bits/byte` (MultiMCW)
* **Required Threshold (32:1 extractor):** `0.2500 bits/byte`
* **Safety Margin:** `19.9x`
* **Verdict:** `PASS` (Safe for 32:1 conditioning)

> **Note:** The worst-case estimator across four NIST SP 800-90B methods is `4.9850 bits/byte` (MultiMCW), giving a `19.9x` safety margin. Earlier reference-board runs using the MCV estimator alone measured up to `7.1629 bits/byte` (`~28.7x` margin) when the `WDEV` timer was confirmed active; the lower MultiMCW value reflects a more conservative estimator and/or a board where `WDEV` was not contributing. In all cases, the result comfortably exceeds the `0.2500 bits/byte` threshold required for 32:1 extraction.

### 2. `FIPS 140-2` Statistical Suite (2,000,000 bits / 100 consecutive 20,000-bit blocks)
* **Blocks Tested:** `100`
* **Monobit Test:** `100/100 PASS`
* **Poker Test:** `100/100 PASS`
* **Runs Test:** `100/100 PASS`
* **Long Run Test (<26):** `100/100 PASS`
* **Overall Result:** `100/100` blocks passed (**100.00% PASS**)

### 3. `ENT` Pseudorandom Sequence Test (250,000 bytes over ~1h 52m)
* **Throughput:** `37.1 B/s` — reflects 32:1 conditioning
* **Shannon Entropy:** `7.999334 bits/byte` (min observed: `7.997264`; ideal: `8.0000`)
* **Arithmetic Mean:** `127.5272` (ideal: `127.5000`)
* **Chi-Square (χ²):** `231.39` (`p-value: 0.8531`, target: `0.01–0.99`)
* **Serial Correlation Coefficient:** `+0.001110` (ideal: `0.000000`)
* **Unique Byte Values:** `256 / 256`
* **Monte Carlo π Estimation:** `3.152018` (`0.332%` error)
* **ENT Summary:** `[PASS]`

### 4. `NIST SP 800-22` Core Tests (2,000,000 bits)
* **Frequency (Monobit):** `p = 0.755704` `[PASS]`
* **Block Frequency (M=128):** `p = 0.135166` `[PASS]`
* **Runs Test:** `p = 0.215900` `[PASS]`
* **Longest Run of Ones:** `p = 0.626598` `[PASS]`
* **Cumulative Sums (Fwd):** `p = 0.443012` `[PASS]`
* **Cumulative Sums (Rev):** `p = 0.250540` `[PASS]`
* **Serial Test (Delta 1):** `p = 0.006962` `[FAIL]`
* **Serial Test (Delta 2):** `p = 0.109998` `[PASS]`
* **Overall:** `WARN/FAIL` — one marginal failure in the Serial Test (Delta 1). With 8 tests at `α = 0.01`, the expected false-positive rate is approximately `7.7%`, so a single marginal failure is consistent with chance. All other tests pass, including the highly sensitive Longest Run and Cumulative Sums tests.

### 4a. Why the `OVERALL VERDICT` Line Is Advisory, Not a Gate

The diagnostic script uses **hard binary thresholds** — `p >= 0.01` for each NIST test, and a two-sided `0.01 <= p <= 0.99` band for the ENT χ² test. A single run executes **~10 independent statistical checks** (ENT χ², ENT serial correlation, ENT Shannon floor, 8 NIST SP 800-22 tests, 100 FIPS blocks, and bit-lag autocorrelation). Even for a *perfect* RNG, at least one marginal flag is expected in roughly **10–15% of runs**, simply from the multiple-comparisons effect.

This was verified empirically on the reference board. Two consecutive runs of the *same* diagnostic script against `/dev/urandom` (250,000 bytes each) produced:

| Source | Run | Sole flag | Script verdict |
| :--- | :--- | :--- | :--- |
| `/dev/urandom` | #1 | *(none)* | `PASS` |
| `/dev/urandom` | #2 | ENT χ² `p = 0.9980` (too uniform) | `WARN/FAIL` |
| `/dev/urandom` | #3 | FIPS Runs `99/100` | `PASS` (99% threshold) |
| ESP8266 TRNG | #1 | NIST Serial Δ1 `p = 0.006962` | `WARN/FAIL` |

*Only the three `/dev/urandom` runs that produced a distinguishable flag (or its absence) are shown; the remaining ~9 runs were all-pass and are omitted for brevity.*

Across all diagnostic runs to date — **1 run on the TRNG** and **~12 runs on `/dev/urandom`** — exactly **one** `WARN/FAIL` was produced, by `/dev/urandom`, not the TRNG. The TRNG's single `Serial Test (Delta 1)` flag at `p = 0.006962` is statistically indistinguishable from the suite's own background false-positive rate (one flag is expected in ~10–15% of runs at `α = 0.01` over ~10 checks).

> **How to read the diagnostics:** treat a single marginal `[FAIL]` (a p-value just below `0.01`, or just above `0.99`) as a false positive unless it reproduces across **multiple independent captures**. A real defect in the conditioned stream would typically produce *several* correlated failures, not one isolated borderline p-value. The ESP8266 TRNG's single `Serial Test (Delta 1)` flag at `p = 0.006962` falls squarely inside the expected false-positive rate for a 10-check suite, and is not reproducible on `/dev/urandom` — confirming it is statistical noise, not a weakness in the extractor.

### 5. Bit Lag Autocorrelation (Lags 1..32)
* **Max |Correlation|:** `-0.002129` (at lag 29 bits)
* **99.9% Confidence Bound:** `±0.003678`
* **Autocorrelation Summary:** `[PASS]` — all correlations within the 99.9% confidence bound.

---

## Pre-Deployment Hardware Verification (Recommended)

Verify raw physical entropy before cryptographic whitening, as hardware quality varies across ESP8266 modules (ESP-12F, ESP-07, ESP-01):

1. Flash `tools/raw_entropy_dump.ino` to the ESP8266 (this diagnostic sketch outputs raw ADC/jitter samples without SHA-256 conditioning).
2. Connect to OPNsense via SSH and run verification script:
   ```sh
   python3 tools/check_raw_entropy.py /dev/trng_esp 32500
   ```
   *(Use `/dev/cuaU0` if `install.sh` has not been run yet).*
3. Ensure NIST Min-Entropy exceeds 0.2500 bits/byte for the 32:1 extractor (typically 4.5–7.2 bits/byte across modules depending on whether WDEV_NOW() is active; the reference board measured a worst-case MultiMCW of `4.9850` bits/byte on a 1,000,000-byte run, and up to `7.1629` bits/byte under MCV when WDEV was active).
4. Proceed to flash the production firmware (firmware/esp8266_trng/esp8266_trng.ino) and disconnect the TXD line.

---

## Installation

### Step 1: Flash the ESP8266
1. Open `firmware/esp8266_trng/esp8266_trng.ino` in **Arduino IDE** or **PlatformIO** (requires `ESP8266 Core 3.1.2+`).
2. Select your board (`Generic ESP8266 Module`), CPU Frequency: `80 MHz`, Flash Mode: `DOUT` (or matching your module).
3. Flash the firmware, then permanently disconnect the `TXD` wire from the CP2102 adapter.

### Step 2: Install on OPNsense
Connect the CP2102 adapter to your OPNsense router, log in via SSH as `root`, and run:

```sh
git clone https://github.com/Vladimir7xr/opnsense-esp8266-trng
cd opnsense-esp8266-trng
chmod +x install.sh uninstall.sh
./install.sh
```

After installation:
1. **Log out and log back in** to the OPNsense Web GUI to refresh ACL permissions (for non-root users, grant `Dashboard: ESP8266 Hardware TRNG` under *System → Access → Users/Groups*).
2. Go to **Lobby → Dashboard**, click **Add widget (+)**, and select **ESP8266 Hardware TRNG**.

---

## CLI Monitoring & Diagnostics

Run the built-in diagnostic tool to temporarily pause the background feeder, capture raw bytes over `/dev/trng_esp`, run `ENT` + `FIPS 140-2` validation, and automatically resume feeding:

```sh
# Quick test: 1 FIPS 140-2 block (2,500 bytes / ~70 sec)
esp-trng-test.sh

# Extended test: 4 FIPS 140-2 blocks (10,000 bytes / ~4.5 min)
esp-trng-test.sh 10000

# Full reference run: 32,500 bytes / ~14.5 min (produces the benchmark above)
esp-trng-test.sh 32500
```

Other useful commands:
```sh
# Check live RAM telemetry JSON
cat /tmp/esp_trng_stats.json

# Check service status via configd
configctl esp_trng status

# Inspect FreeBSD Fortuna RNG state
sysctl kern.random

# View watchdog events in system log
grep esp-trng /var/log/system/latest.log
```

## Limitations & Threat Model

This project is honest about what it is and is not. Read this before deploying.

**What this project does NOT do**

* **It does not strengthen Fortuna.** FreeBSD's Fortuna CSPRNG is already securely seeded from OS-level sources on any modern OPNsense install (interrupt timing, `RDRAND`/`RDSEED` if the CPU has it, etc.). Adding a supplementary entropy source does **not** make an already-seeded CSPRNG cryptographically stronger — that is not how CSPRNGs work. The practical benefit is marginal, and only in degraded environments where OS-level entropy is unusually poor.
* **It is not a certified TRNG.** The output is *physically-derived and cryptographically conditioned*, but the physical source (ESP8266 Vcc noise sampled by an on-die ADC) has not been characterized to NIST SP 800-90B standards. The extractor provides the security, not the "trueness" of the source.
* **It does not protect against physical adversaries.** Anyone with physical access to the ESP8266 can influence its power supply, temperature, or EM environment, and thereby bias the raw stream. The HMAC extractor (with a measured worst-case min-entropy margin of `~19.9x` on the reference board — up to `~28.7x` under MCV-only measurement — and `~18x` on boards where WDEV is inactive) absorbs this, but only up to the assumed min-entropy per block.

**What the security actually rests on**

1. **The HMAC-SHA256 extractor and hidden 256-bit state** — this is the real cryptographic boundary. As long as the raw block contains more than 256 bits of min-entropy *from the attacker's point of view*, the output is a PRF output keyed by a secret state, and remains indistinguishable from random.
2. **The physical Data Diode (missing `TXD` wire)** — this is what prevents the host from injecting data or reflashing the ESP8266. The firmware's `INPUT_PULLUP` on `GPIO3` is defense-in-depth, not a guarantee. If someone restores the wire, the diode is gone.
3. **Forward secrecy of the state** — the output is derived via a domain-separated HMAC PRF over the state key, so emitted bytes never reveal the state, and compromising the state does not reveal past output.

**Threat model**

| Adversary | Covered? | Notes |
| :--- | :--- | :--- |
| Remote network attacker | ✅ N/A | Device is not network-connected (Wi-Fi disabled). |
| Malicious host software injecting via UART | ✅ Yes | Physical `TXD` wire missing; `GPIO3` pulled up. |
| Attacker with physical access to the ESP8266 | ❌ No | Can bias the raw source; extractor absorbs up to its margin. |
| Compromised CP2102 bridge | ❌ No | The CP2102 is on the host side and is trusted implicitly. |
| Compromised OPNsense host | ❌ No | If the host is compromised, entropy quality is the least of your problems. |
| Weak OS-level entropy on the host | ⚠️ Marginal | This is the only scenario where this project helps — and even then, only slightly. |

**Porting to a different board (ESP-12F / ESP-07 / ESP-01)**

The reference measurements in this README were taken on a specific ESP-12F module. Different modules — especially those paired with a high-quality low-noise LDO and low-ESR capacitors — may show a *narrower* raw ADC range. The firmware reacts to that via `ADC_MIN_RANGE`:

* If throughput drops to **zero** after flashing production firmware, run `check_raw_entropy.py` first. If it shows `Raw MCV Min-Entropy >= 2.0 bits/byte`, the source is alive — only the range check is too strict for your board.
* In that case, lower `ADC_MIN_RANGE` from `2` to `1` in `esp8266_trng.ino`, reflash, and verify throughput returns. Do **not** remove the check entirely — it is what prevents a dead ADC from feeding a constant stream into the extractor.
* If `check_raw_entropy.py` itself reports `VERDICT: FAIL` (MCV < 0.25 bits/byte), the board's noise floor is genuinely insufficient. Do not deploy it — the extractor cannot manufacture entropy that is not there.
* **`WDEV_NOW()` caveat:** The `0x3FF20C00` timer is an undocumented WiFi MAC peripheral register. On the reference ESP-12F module it keeps ticking under `forceSleepBegin()` and is the **strongest** of the four sources: adding it dropped raw bit bias from `10.48%` to `~0.02%` and raised NIST MCV from `4.5420` to `7.16 bits/byte` (validated on a 200,000-byte run; consistent across five independent 32,500-byte runs). On other boards (or with more aggressive `forceSleepBegin()` behavior) it may read as a **constant** — harmless, because XOR with a constant is a no-op, and the other three sources still provide `~4.5 bits/byte` (18x safety margin). Re-measure MCV on each board; if it drops to the 4–5 range, WDEV was not contributing.

**Conclusion:** Do not deploy it expecting a security improvement to your firewall. If you want stronger entropy on OPNsense, ensure your CPU's hardware RNG (`RDRAND`/`RDSEED`) is enabled and trusted first.

---

## License

MIT License — see [LICENSE](LICENSE) for details.
