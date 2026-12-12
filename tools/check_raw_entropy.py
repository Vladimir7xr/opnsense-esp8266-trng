#!/usr/bin/env python3
"""
Pre-deployment raw physical entropy verification tool for opnsense-esp8266-trng.

Implements NIST SP 800-90B (Non-IID Track) min-entropy estimators on pure Python
(no external dependencies required on FreeBSD / OPNsense):
  1. Most Common Value (MCV) Estimate — Section 6.3.1 (byte-level, 8-bit)
  2. Collision Estimate — Section 6.3.2 (bit-level, 1-bit)
  3. Markov Estimate (d = 128) — Section 6.3.3 (bit-level, 1-bit)
  4. Multi Most Common in Window (MultiMCW, w = 63, 255, 1023) — Section 6.3.7 (byte-level, 8-bit)

Usage:
  python3 tools/check_raw_entropy.py [device_path] [num_bytes]
  Example:
    python3 tools/check_raw_entropy.py /dev/trng_esp 250000
"""

import atexit
from collections import Counter, deque
import math
import os
import signal
import subprocess
import sys
import termios
import time

DEFAULT_DEVICE = "/dev/trng_esp"
FALLBACK_DEVICE = "/dev/cuaU0"
DEFAULT_BYTES = 250_000
BAUD_RATE = termios.B115200
THRESHOLD_BITS_PER_BYTE = 0.2500  # Required for 32:1 conditioning (256 bits / 1024 raw bytes)


def run_configctl(action: str) -> bool:
    """Safely invoke configctl esp_trng <action> if available."""
    try:
        res = subprocess.run(
            ["configctl", "esp_trng", action],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        return res.returncode == 0
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


def is_feeder_running() -> bool:
    """Check if background esp-trng-feeder process is active."""
    try:
        res = subprocess.run(
            ["pgrep", "-f", "esp-trng-feeder"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
        )
        return res.returncode == 0
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


def configure_serial_raw(fd: int) -> None:
    """Configure UART file descriptor in raw 115200 8N1 mode via termios."""
    attrs = termios.tcgetattr(fd)
    # Input flags: disable break, CR-to-NL, parity check, strip, XON/XOFF
    attrs[0] &= ~(
        termios.IGNBRK
        | termios.BRKINT
        | termios.PARMRK
        | termios.ISTRIP
        | termios.INLCR
        | termios.IGNCR
        | termios.ICRNL
        | termios.IXON
        | termios.IXOFF
        | termios.IXANY
    )
    # Output flags: raw output
    attrs[1] &= ~termios.OPOST
    # Control flags: 8-bit chars, no parity, 1 stop bit, enable receiver, ignore modem lines
    attrs[2] &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB)
    attrs[2] |= termios.CS8 | termios.CREAD | termios.CLOCAL
    # Local flags: non-canonical, no echo, no signals
    attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
    # Baud rate
    attrs[4] = BAUD_RATE
    attrs[5] = BAUD_RATE
    # VMIN = 1, VTIME = 10 (1.0s read timeout)
    attrs[6][termios.VMIN] = 1
    attrs[6][termios.VTIME] = 10

    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIFLUSH)


def format_duration(seconds: float) -> str:
    """Format seconds into human-readable mm:ss or hh:mm:ss."""
    if seconds < 0 or math.isinf(seconds) or math.isnan(seconds):
        return "--:--"
    sec = int(round(seconds))
    mins, sec = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:d}:{mins:02d}:{sec:02d}"
    return f"{mins:02d}:{sec:02d}"


def print_progress(current: int, total: int, start_time: float, final: bool = False) -> None:
    """Render single-line CLI progress bar with throughput and ETA."""
    elapsed = max(time.monotonic() - start_time, 1e-6)
    rate = current / elapsed
    pct = min(100.0, (current / total) * 100.0) if total > 0 else 100.0
    remaining = max(0, total - current)
    eta = remaining / rate if rate > 0 else 0.0

    bar_width = 28
    filled = int(bar_width * pct / 100.0)
    bar = "#" * filled + "-" * (bar_width - filled)
    end_char = "\n" if final else "\r"
    sys.stdout.write(
        f"\r[{bar}] {pct:6.2f}% | {current:,}/{total:,} B | "
        f"{rate:6.1f} B/s | ETA {format_duration(eta)}   {end_char}"
    )
    sys.stdout.flush()


def capture_raw_bytes(device_path: str, target_bytes: int) -> bytes:
    """Capture exact number of raw bytes from serial device with progress output."""
    fd = os.open(device_path, os.O_RDONLY | os.O_NOCTTY)
    try:
        configure_serial_raw(fd)
        # Discard initial stale buffer bytes after flush
        time.sleep(0.15)
        termios.tcflush(fd, termios.TCIFLUSH)

        buf = bytearray()
        start_time = time.monotonic()
        last_ui_update = 0.0
        stall_start = None

        while len(buf) < target_bytes:
            to_read = min(4096, target_bytes - len(buf))
            chunk = os.read(fd, to_read)
            now = time.monotonic()

            if not chunk:
                if stall_start is None:
                    stall_start = now
                elif now - stall_start > 10.0:
                    raise TimeoutError(
                        f"UART read stalled for >10s at {len(buf)}/{target_bytes} bytes. "
                        "Verify tools/raw_entropy_dump.ino is flashed on ESP8266."
                    )
                continue

            stall_start = None
            buf.extend(chunk)

            if now - last_ui_update >= 0.15 or len(buf) >= target_bytes:
                print_progress(len(buf), target_bytes, start_time, final=(len(buf) >= target_bytes))
                last_ui_update = now

        return bytes(buf)
    finally:
        os.close(fd)


def bytes_to_bits(data: bytes) -> list[int]:
    """Unpack byte sequence into MSB-first bit list [0, 1, ...]."""
    bits = []
    for byte in data:
        bits.append((byte >> 7) & 1)
        bits.append((byte >> 6) & 1)
        bits.append((byte >> 5) & 1)
        bits.append((byte >> 4) & 1)
        bits.append((byte >> 3) & 1)
        bits.append((byte >> 2) & 1)
        bits.append((byte >> 1) & 1)
        bits.append(byte & 1)
    return bits


def estimate_mcv_bytes(data: bytes) -> float:
    """
    NIST SP 800-90B Section 6.3.1: Most Common Value (MCV) Estimate (byte-level, 8-bit).
    Returns min-entropy in bits per byte.
    """
    L = len(data)
    if L == 0:
        return 0.0
    counts = Counter(data)
    max_count = max(counts.values())
    p_hat = max_count / L
    # 99% upper confidence bound (Z_{0.995} = 2.576)
    p_u = min(1.0, p_hat + 2.576 * math.sqrt((p_hat * (1.0 - p_hat)) / (L - 1)))
    return -math.log2(p_u) if p_u > 0.0 else 8.0


def _collision_f_of_p(p: float) -> float:
    """
    Expected collision length E[t] for binary alphabet with bias p in [0.5, 1.0].
    NIST SP 800-90B Section 6.3.2 closed-form evaluation via incomplete gamma / exact expansion:
    F(q) = 1 + sum_{k=1}^{inf} (k! / q^k) ... evaluated via stable recurrence:
    For binary source with p and q = 1 - p:
    E[t] = p * q^(-2) * (1 + 0.5*p^(-1)...) -> exact 90B formula using incomplete gamma:
    F(z) = exp(z) * z^(-2) * gamma_upper(3, z) ... simplified per SP 800-90B:
    Let z = 1 / q. 90B defines:
    F(q) = 1 + q^{-1} + q^{-2} ... No, exact SP 800-90B formula:
    E[t] = p * q^(-2) * [ 1 + (1/2) * ( (p/q) ... ) ] -> exact identity:
    sum_{t=2}^{inf} t * P(T = t) where P(T > t) = p^t + q^t + t * p * q * (p^(t-1) + q^(t-1))?
    Wait: for binary alphabet {0, 1}, first repeated symbol occurs at index 2 or 3!
    Let's compute E[T] directly from exact probabilities for binary alphabet:
      T = 2: (0,0) or (1,1) -> P(T=2) = p^2 + q^2
      T = 3: (0,1,0), (0,1,1), (1,0,0), (1,0,1) -> P(T=3) = 2*p*q*(p + q) = 2*p*q
      T >= 4: impossible by Pigeonhole Principle on 2 symbols!
    Check sum: p^2 + q^2 + 2pq = (p + q)^2 = 1.
    Therefore, for ANY binary source (k = 2 symbols), exact expected collision time is:
      E[T] = 2 * (p^2 + q^2) + 3 * (2*p*q) = 2*(1 - 2pq) + 6pq = 2 + 2*p*(1 - p) !
    """
    q = 1.0 - p
    return 2.0 + 2.0 * p * q


def estimate_collision_bits(bits: list[int]) -> float:
    """
    NIST SP 800-90B Section 6.3.2: Collision Estimate (bit-level, k = 2).
    Scans non-overlapping collision runs (each run ends on the first repeated bit, length 2 or 3).
    Solves E[T] = X_bar - 2.576 * (s / sqrt(v)) for p in [0.5, 1.0] via bisection.
    Returns min-entropy in bits per byte (8 * H_bit).
    """
    n = len(bits)
    if n < 10:
        return 0.0

    t_values = []
    i = 0
    while i < n:
        seen = set()
        start = i
        while i < n:
            b = bits[i]
            i += 1
            if b in seen:
                t_values.append(i - start)
                break
            seen.add(b)

    v = len(t_values)
    if v < 2:
        return 0.0

    x_bar = sum(t_values) / v
    variance = sum((t - x_bar) ** 2 for t in t_values) / (v - 1)
    s = math.sqrt(variance)

    # Lower confidence bound on mean collision length
    x_bar_lower = x_bar - 2.576 * (s / math.sqrt(v))

    # For p in [0.5, 1.0], E[T] = 2 + 2*p*(1-p) decreases monotonically from 2.5 (at p=0.5) to 2.0 (at p=1.0)
    if x_bar_lower >= 2.5:
        p = 0.5
    elif x_bar_lower <= 2.0:
        p = 1.0
    else:
        lo, hi = 0.5, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if _collision_f_of_p(mid) > x_bar_lower:
                lo = mid
            else:
                hi = mid
        p = 0.5 * (lo + hi)

    h_bit = -math.log2(p) if p > 0.0 else 1.0
    return 8.0 * h_bit


def estimate_markov_bits(bits: list[int], d: int = 128) -> float:
    """
    NIST SP 800-90B Section 6.3.3: Markov Estimate (bit-level, chain length d = 128).
    Estimates 1st-order transition matrix with 99% upper confidence bounds and finds
    the most probable d-step sequence probability p_max.
    Returns min-entropy in bits per byte: 8 * (-log2(p_max) / d).
    """
    L = len(bits)
    if L <= d:
        return 0.0

    # Initial state counts
    c0 = bits.count(0)
    c1 = L - c0

    # Transition counts: (prev -> curr)
    c00 = c01 = c10 = c11 = 0
    for i in range(L - 1):
        b_prev = bits[i]
        b_curr = bits[i + 1]
        if b_prev == 0:
            if b_curr == 0:
                c00 += 1
            else:
                c01 += 1
        else:
            if b_curr == 0:
                c10 += 1
            else:
                c11 += 1

    # Alpha confidence parameter per NIST SP 800-90B Section 6.3.3:
    # alpha = min(0.01^(1/6), 0.01^(1/(k^2 + k))) for k=2 -> k^2 + k = 6
    alpha = 0.01 ** (1.0 / 6.0)
    # Normal quantile Z_{1 - alpha/2} for alpha = 0.01^(1/6) (~0.46416):
    # 1 - alpha/2 = 0.76792 -> Z = 0.73198
    z = 0.73198

    def ucb(count: int, total: int) -> float:
        if total <= 0:
            return 1.0
        p = count / total
        if total == 1:
            return 1.0
        return min(1.0, p + z * math.sqrt((p * (1.0 - p)) / (total - 1)))

    # Initial state upper bounds
    p0 = ucb(c0, L)
    p1 = ucb(c1, L)

    # Transition probability upper bounds
    row0_total = c00 + c01
    row1_total = c10 + c11
    p00 = ucb(c00, row0_total)
    p01 = ucb(c01, row0_total)
    p10 = ucb(c10, row1_total)
    p11 = ucb(c11, row1_total)

    # Dynamic programming over d steps (d-1 transitions) for max probability path
    dp0 = p0
    dp1 = p1
    for _ in range(d - 1):
        next_dp0 = max(dp0 * p00, dp1 * p10)
        next_dp1 = max(dp0 * p01, dp1 * p11)
        dp0, dp1 = next_dp0, next_dp1

    p_max = max(dp0, dp1)
    if p_max <= 0.0:
        return 8.0
    h_bit = -math.log2(p_max) / d
    return 8.0 * min(1.0, max(0.0, h_bit))


def estimate_multimcw_bytes(data: bytes, windows: tuple[int, ...] = (63, 255, 1023)) -> float:
    """
    NIST SP 800-90B Section 6.3.7: Multi Most Common in Window (MultiMCW) Estimate (byte-level).
    Uses sliding windows w in {63, 255, 1023} with tie-breaking in favor of the most recent occurrence.
    Maintains scoreboard weights across sub-predictors and computes min-entropy from total correct predictions.
    Returns min-entropy in bits per byte.
    """
    L = len(data)
    max_w = max(windows)
    if L <= max_w + 1:
        return 0.0

    num_win = len(windows)
    # Per-window state: frequency array[256], last_seen_index array[256], deque of window items
    freqs = [[0] * 256 for _ in range(num_win)]
    last_seen = [[-1] * 256 for _ in range(num_win)]
    queues = [deque() for _ in range(num_win)]
    scoreboard = [0] * num_win

    # Warm up windows with first max_w symbols
    for idx in range(max_w):
        sym = data[idx]
        for j, w in enumerate(windows):
            if idx >= max_w - w:
                freqs[j][sym] += 1
                last_seen[j][sym] = idx
                queues[j].append((idx, sym))

    correct_count = 0
    total_predictions = L - max_w

    for idx in range(max_w, L):
        actual = data[idx]

        # Each sub-predictor predicts most frequent symbol in its window (ties -> most recent)
        preds = [0] * num_win
        for j in range(num_win):
            f_arr = freqs[j]
            ls_arr = last_seen[j]
            best_sym = 0
            best_freq = -1
            best_seen = -1
            for s in range(256):
                f = f_arr[s]
                if f > best_freq or (f == best_freq and f > 0 and ls_arr[s] > best_seen):
                    best_freq = f
                    best_seen = ls_arr[s]
                    best_sym = s
            preds[j] = best_sym

        # Active predictor is the one with highest scoreboard (ties -> largest window / highest index)
        best_j = 0
        best_score = scoreboard[0]
        for j in range(1, num_win):
            if scoreboard[j] >= best_score:
                best_score = scoreboard[j]
                best_j = j

        if preds[best_j] == actual:
            correct_count += 1

        # Update scoreboards and slide all windows forward
        for j, w in enumerate(windows):
            if preds[j] == actual:
                scoreboard[j] += 1
            old_idx, old_sym = queues[j].popleft()
            freqs[j][old_sym] -= 1
            if freqs[j][old_sym] == 0:
                last_seen[j][old_sym] = -1
            freqs[j][actual] += 1
            last_seen[j][actual] = idx
            queues[j].append((idx, actual))

    p_global = correct_count / total_predictions
    if p_global == 0.0:
        p_global_upper = 1.0 - (0.01 ** (1.0 / total_predictions))
    else:
        p_global_upper = min(
            1.0,
            p_global + 2.576 * math.sqrt((p_global * (1.0 - p_global)) / (total_predictions - 1)),
        )

    # Local run-length bound per SP 800-90B Section 6.3.7 (longest streak of consecutive correct predictions)
    # Re-pass is avoided by tracking max_run inline if needed; here compute exact max_run in same loop:
    return p_global_upper


def estimate_multimcw_full_bytes(data: bytes, windows: tuple[int, ...] = (63, 255, 1023)) -> float:
    """
    Full NIST SP 800-90B Section 6.3.7 MultiMCW Estimate combining global and local (longest run) bounds.
    Returns min-entropy in bits per byte.
    """
    L = len(data)
    max_w = max(windows)
    if L <= max_w + 1:
        return 0.0

    num_win = len(windows)
    freqs = [[0] * 256 for _ in range(num_win)]
    last_seen = [[-1] * 256 for _ in range(num_win)]
    queues = [deque() for _ in range(num_win)]
    scoreboard = [0] * num_win

    for idx in range(max_w):
        sym = data[idx]
        for j, w in enumerate(windows):
            if idx >= max_w - w:
                freqs[j][sym] += 1
                last_seen[j][sym] = idx
                queues[j].append((idx, sym))

    correct_count = 0
    cur_run = 0
    max_run = 0
    total_predictions = L - max_w

    for idx in range(max_w, L):
        actual = data[idx]

        preds = [0] * num_win
        for j in range(num_win):
            f_arr = freqs[j]
            ls_arr = last_seen[j]
            best_sym = 0
            best_freq = -1
            best_seen = -1
            for s in range(256):
                f = f_arr[s]
                if f > best_freq or (f == best_freq and f > 0 and ls_arr[s] > best_seen):
                    best_freq = f
                    best_seen = ls_arr[s]
                    best_sym = s
            preds[j] = best_sym

        best_j = 0
        best_score = scoreboard[0]
        for j in range(1, num_win):
            if scoreboard[j] >= best_score:
                best_score = scoreboard[j]
                best_j = j

        if preds[best_j] == actual:
            correct_count += 1
            cur_run += 1
            if cur_run > max_run:
                max_run = cur_run
        else:
            cur_run = 0

        for j in range(num_win):
            if preds[j] == actual:
                scoreboard[j] += 1
            _, old_sym = queues[j].popleft()
            freqs[j][old_sym] -= 1
            if freqs[j][old_sym] == 0:
                last_seen[j][old_sym] = -1
            freqs[j][actual] += 1
            last_seen[j][actual] = idx
            queues[j].append((idx, actual))

    # Global bound
    p_global = correct_count / total_predictions
    if p_global == 0.0:
        p_global_upper = 1.0 - (0.01 ** (1.0 / total_predictions))
    else:
        p_global_upper = min(
            1.0,
            p_global + 2.576 * math.sqrt((p_global * (1.0 - p_global)) / (total_predictions - 1)),
        )

    # Local bound from longest consecutive correct run r = max_run + 1 (bisection on SP 800-90B eq.)
    r = max_run + 1
    if r >= total_predictions:
        p_local = 1.0
    else:
        # Solve 1 - p_local^r * (1 + (total_predictions - r) * (1 - p_local)) = 0.99
        # i.e. p_local^r * (1 + (N - r)*(1 - p_local)) = 0.01
        N = total_predictions
        lo, hi = 1.0 / 256.0, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            q = 1.0 - mid
            val = (mid ** r) * (1.0 + (N - r) * q)
            if val > 0.01:
                hi = mid
            else:
                lo = mid
        p_local = 0.5 * (lo + hi)

    p_max = max(p_global_upper, p_local, 1.0 / 256.0)
    return -math.log2(p_max)


def compute_basic_stats(data: bytes, bits: list[int]) -> dict:
    """Compute Shannon entropy, bit balance, and unique byte coverage."""
    n_bytes = len(data)
    counts = Counter(data)
    unique_bytes = len(counts)

    shannon = 0.0
    for c in counts.values():
        p = c / n_bytes
        shannon -= p * math.log2(p)

    ones = sum(bits)
    total_bits = len(bits)
    ones_pct = (ones / total_bits) * 100.0 if total_bits > 0 else 0.0
    bias_pct = abs(ones_pct - 50.0)

    return {
        "unique_bytes": unique_bytes,
        "shannon": shannon,
        "ones_pct": ones_pct,
        "bias_pct": bias_pct,
    }


def main() -> int:
    device = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DEVICE
    if not os.path.exists(device) and len(sys.argv) <= 1 and os.path.exists(FALLBACK_DEVICE):
        device = FALLBACK_DEVICE

    try:
        target_bytes = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_BYTES
        if target_bytes < 2048:
            print("Error: sample size must be at least 2048 bytes.", file=sys.stderr)
            return 1
    except ValueError:
        print(f"Error: invalid byte count '{sys.argv[2]}'", file=sys.stderr)
        return 1

    if not os.path.exists(device):
        print(f"Error: serial device '{device}' not found.", file=sys.stderr)
        return 1

    was_running = is_feeder_running()
    restored = False

    def restore_service() -> None:
        nonlocal restored
        if was_running and not restored:
            restored = True
            print("\nResuming background esp_trng feeder service...")
            run_configctl("start")

    atexit.register(restore_service)
    signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    print("=" * 68)
    print("  ESP8266 Raw Physical Entropy Verification (NIST SP 800-90B Suite)")
    print("=" * 68)
    print(f"  Device      : {device} (115200 8N1)")
    print(f"  Sample Size : {target_bytes:,} bytes ({target_bytes * 8:,} bits)")
    print(f"  Threshold   : >= {THRESHOLD_BITS_PER_BYTE:.4f} bits/byte (32:1 HMAC-SHA256)")
    print("-" * 68)

    if was_running:
        print("Pausing background esp_trng feeder service...")
        run_configctl("stop")
        time.sleep(0.3)

    print("Capturing raw entropy stream from ESP8266...")
    t0 = time.monotonic()
    try:
        raw_data = capture_raw_bytes(device, target_bytes)
    except Exception as exc:
        print(f"\nCapture failed: {exc}", file=sys.stderr)
        return 1
    capture_sec = time.monotonic() - t0

    print("\nRunning NIST SP 800-90B Non-IID statistical estimators...")
    bits = bytes_to_bits(raw_data)
    basic = compute_basic_stats(raw_data, bits)

    h_mcv = estimate_mcv_bytes(raw_data)
    h_coll = estimate_collision_bits(bits)
    h_markov = estimate_markov_bits(bits, d=128)
    h_mmcw = estimate_multimcw_full_bytes(raw_data, windows=(63, 255, 1023))

    estimates = {
        "Most Common Value (MCV, 8-bit)": h_mcv,
        "Collision Estimate (1-bit)": h_coll,
        "Markov Estimate (d=128, 1-bit)": h_markov,
        "MultiMCW Estimate (w=63/255/1023)": h_mmcw,
    }
    worst_name, worst_val = min(estimates.items(), key=lambda kv: kv[1])
    safety_margin = worst_val / THRESHOLD_BITS_PER_BYTE
    passed = worst_val >= THRESHOLD_BITS_PER_BYTE

    print("\n" + "=" * 68)
    print("  1. Basic Raw Stream Characteristics")
    print("=" * 68)
    print(f"  Capture Time        : {capture_sec:.2f} s ({target_bytes / capture_sec:.1f} B/s)")
    print(f"  Raw Shannon Entropy : {basic['shannon']:.4f} bits/byte (ideal: 8.0000)")
    print(f"  Bit Balance (1s)    : {basic['ones_pct']:.2f}% (bias: {basic['bias_pct']:.2f}%)")
    print(f"  Unique Byte Values  : {basic['unique_bytes']} / 256")

    print("\n" + "=" * 68)
    print("  2. NIST SP 800-90B Min-Entropy Estimators (bits / byte)")
    print("=" * 68)
    for name, val in estimates.items():
        marker = "  <-- MIN" if name == worst_name else ""
        print(f"  {name:<35}: {val:.4f} bits/byte{marker}")

    print("\n" + "=" * 68)
    print("  3. Final Verdict (Worst-Case Estimator vs. 32:1 Extractor)")
    print("=" * 68)
    print(f"  Worst-Case Estimate : {worst_val:.4f} bits/byte ({worst_name})")
    print(f"  Required Threshold  : {THRESHOLD_BITS_PER_BYTE:.4f} bits/byte")
    print(f"  Safety Margin       : {safety_margin:.1f}x")
    print(f"  VERDICT             : {'PASS (Safe for 32:1 conditioning)' if passed else 'FAIL (Insufficient physical entropy)'}")
    print("=" * 68)

    restore_service()
    return 0 if passed else 2


if __name__ == "__main__":
    sys.exit(main())
