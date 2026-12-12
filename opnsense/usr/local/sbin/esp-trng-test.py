#!/usr/bin/env python3
"""
tools/esp-trng-test.py
Diagnostic test suite for conditioned TRNG output (post-HMAC-SHA256).
Implemented in pure Python (stdlib only) for OPNsense / FreeBSD.
Includes: ENT metrics, FIPS 140-2 (4 tests), core NIST SP 800-22 suite, and autocorrelation.
"""

import argparse
import collections
import math
import os
import subprocess
import sys
import time


# ==============================================================================
# FORMATTING HELPERS
# ==============================================================================

def format_duration(seconds: float) -> str:
    """Format seconds into human-readable HHh MMm SSs or MMm SSs."""
    if seconds < 0 or math.isinf(seconds) or math.isnan(seconds):
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes:02d}m {secs:02d}s"


# ==============================================================================
# SPECIAL MATH FUNCTIONS (PURE PYTHON REPLACEMENT FOR SCIPY.SPECIAL)
# ==============================================================================

def igamc(a: float, x: float) -> float:
    """Upper regularized incomplete gamma function Q(a, x) = 1 - P(a, x)."""
    if x < 0.0 or a <= 0.0:
        return 1.0
    if x == 0.0:
        return 1.0

    # Series expansion for x < a + 1
    if x < a + 1.0:
        ap = a
        delt = 1.0 / a
        summ = delt
        for _ in range(1000):
            ap += 1.0
            delt *= x / ap
            summ += delt
            if abs(delt) < abs(summ) * 1e-14:
                break
        p = summ * math.exp(-x + a * math.log(x) - math.lgamma(a))
        return max(0.0, min(1.0, 1.0 - p))

    # Continued fraction (Lentz's method) for x >= a + 1
    b = x + 1.0 - a
    c = 1.0 / 1e-30
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < 1e-30:
            d = 1e-30
        c = b + an / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        delt = d * c
        h *= delt
        if abs(delt - 1.0) < 1e-14:
            break
    q = math.exp(-x + a * math.log(x) - math.lgamma(a)) * h
    return max(0.0, min(1.0, q))


def chi2_p_value(chi2_stat: float, df: int) -> float:
    """Compute p-value for a Chi-square distribution."""
    if chi2_stat < 0:
        return 1.0
    return igamc(df / 2.0, chi2_stat / 2.0)


# ==============================================================================
# OPNSENSE SERVICE CONTROL AND UART CAPTURE
# ==============================================================================

def service_control(action: str) -> bool:
    """Stop or start the esp_trng service via configctl."""
    try:
        res = subprocess.run(
            ["configctl", "esp_trng", action],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res.returncode == 0
    except FileNotFoundError:
        return False
    except Exception:
        return False


def configure_tty(device: str, baud: int) -> None:
    """Configure UART port into raw mode via stty (FreeBSD/Linux compatible)."""
    flag = "-f" if sys.platform.startswith("freebsd") else "-F"
    cmd = [
        "stty", flag, device,
        str(baud), "cs8", "-cstopb", "-parenb",
        "raw", "-echo", "-ixon", "-ixoff", "-crtscts",
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def capture_bytes(device: str, baud: int, target_bytes: int) -> tuple[bytes, float]:
    """Read target_bytes from UART device with an ASCII progress bar."""
    configure_tty(device, baud)
    buf = bytearray()
    start_time = time.monotonic()
    last_print = 0.0

    with open(device, "rb", buffering=0) as fd:
        while len(buf) < target_bytes:
            need = min(4096, target_bytes - len(buf))
            chunk = os.read(fd.fileno(), need)
            if not chunk:
                time.sleep(0.005)
                continue
            buf.extend(chunk)

            now = time.monotonic()
            if now - last_print >= 0.2 or len(buf) == target_bytes:
                elapsed = max(now - start_time, 1e-6)
                speed = len(buf) / elapsed
                pct = (len(buf) / target_bytes) * 100.0
                eta = (target_bytes - len(buf)) / speed if speed > 0 else 0.0
                eta_str = format_duration(eta)
                bar_len = 26
                filled = int(bar_len * len(buf) // target_bytes)
                bar = "#" * filled + "-" * (bar_len - filled)
                sys.stdout.write(
                    f"\r  [{bar}] {pct:5.1f}% | {len(buf)}/{target_bytes} B | "
                    f"{speed:5.1f} B/s | ETA {eta_str:<10}"
                )
                sys.stdout.flush()
                last_print = now

    sys.stdout.write("\n")
    total_time = time.monotonic() - start_time
    return bytes(buf), total_time


# ==============================================================================
# 1. ENT TEST SUITE (JOHN WALKER)
# ==============================================================================

def run_ent_suite(data: bytes) -> dict:
    n = len(data)
    counts = collections.Counter(data)

    # 1. Shannon entropy (bits/byte) with finite-sample Miller-Madow bias correction
    entropy = 0.0
    for c in counts.values():
        p = c / n
        entropy -= p * math.log2(p)

    entropy_threshold = max(0.0, 8.0 - (255.0 / (2.0 * n * math.log(2.0))) - 0.002)

    # 2. Chi-square byte distribution (df = 255)
    expected = n / 256.0
    chi2 = sum(((counts[i] - expected) ** 2) / expected for i in range(256))
    chi2_p = chi2_p_value(chi2, 255)

    # 3. Arithmetic mean (ideal = 127.5)
    mean = sum(data) / n

    # 4. Monte Carlo Pi estimation (24-bit X, Y coordinates -> 6 bytes per point)
    num_points = n // 6
    in_circle = 0
    radius_sq = float((1 << 24) - 1) ** 2
    for i in range(0, num_points * 6, 6):
        x = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
        y = (data[i + 3] << 16) | (data[i + 4] << 8) | data[i + 5]
        if (x * x + y * y) <= radius_sq:
            in_circle += 1
    pi_est = (4.0 * in_circle / num_points) if num_points > 0 else 0.0
    pi_err_pct = abs(pi_est - math.pi) / math.pi * 100.0

    # 5. Serial Correlation Coefficient (lag = 1 byte)
    sum_xy = 0.0
    sum_x = 0.0
    sum_x2 = 0.0
    for i in range(n):
        x = data[i]
        y = data[(i + 1) % n]
        sum_xy += x * y
        sum_x += x
        sum_x2 += x * x
    denom = n * sum_x2 - sum_x * sum_x
    scc = ((n * sum_xy - sum_x * sum_x) / denom) if denom != 0 else 0.0

    ent_pass = (0.01 <= chi2_p <= 0.99) and (abs(scc) < 0.01) and (entropy > entropy_threshold)
    return {
        "entropy": entropy,
        "entropy_threshold": entropy_threshold,
        "chi2": chi2,
        "chi2_p": chi2_p,
        "mean": mean,
        "pi_est": pi_est,
        "pi_err_pct": pi_err_pct,
        "scc": scc,
        "pass": ent_pass,
    }


# ==============================================================================
# 2. FIPS 140-2 TESTS (20,000-BIT / 2,500-BYTE BLOCKS)
# ==============================================================================

def fips_test_block(block: bytes) -> dict:
    """Validate a single 2500-byte (20,000-bit) block per FIPS 140-2."""
    assert len(block) == 2500

    # 1. Monobit Test: ones count must be within (9725, 10275)
    ones = sum(b.bit_count() for b in block)
    monobit_ok = 9725 < ones < 10275

    # 2. Poker Test: 5000 nibbles, 2.16 < X < 46.17
    nibbles = [0] * 16
    for b in block:
        nibbles[b >> 4] += 1
        nibbles[b & 0x0F] += 1
    poker_x = (16.0 / 5000.0) * sum(f * f for f in nibbles) - 5000.0
    poker_ok = 2.16 < poker_x < 46.17

    # 3. Runs Test & 4. Long Runs Test (any run >= 26 bits -> FAIL)
    runs_0 = [0] * 7
    runs_1 = [0] * 7
    long_run_fail = False

    cur_bit = (block[0] >> 7) & 1
    cur_len = 0

    for b in block:
        for shift in range(7, -1, -1):
            bit = (b >> shift) & 1
            if bit == cur_bit:
                cur_len += 1
            else:
                if cur_len >= 26:
                    long_run_fail = True
                idx = min(cur_len, 6)
                if cur_bit == 0:
                    runs_0[idx] += 1
                else:
                    runs_1[idx] += 1
                cur_bit = bit
                cur_len = 1

    # Finalize trailing run
    if cur_len >= 26:
        long_run_fail = True
    idx = min(cur_len, 6)
    if cur_bit == 0:
        runs_0[idx] += 1
    else:
        runs_1[idx] += 1

    bounds = {
        1: (2315, 2685),
        2: (1114, 1386),
        3: (527, 723),
        4: (240, 384),
        5: (103, 209),
        6: (103, 209),
    }
    runs_ok = True
    for k, (low, high) in bounds.items():
        if not (low <= runs_0[k] <= high and low <= runs_1[k] <= high):
            runs_ok = False
            break

    return {
        "monobit": monobit_ok,
        "poker": poker_ok,
        "runs": runs_ok,
        "long_run": not long_run_fail,
        "all_ok": monobit_ok and poker_ok and runs_ok and (not long_run_fail),
    }


def run_fips_suite(data: bytes) -> dict:
    block_size = 2500
    num_blocks = len(data) // block_size
    stats = {"total": num_blocks, "passed": 0, "monobit": 0, "poker": 0, "runs": 0, "long_run": 0}

    for i in range(num_blocks):
        res = fips_test_block(data[i * block_size : (i + 1) * block_size])
        if res["monobit"]:
            stats["monobit"] += 1
        if res["poker"]:
            stats["poker"] += 1
        if res["runs"]:
            stats["runs"] += 1
        if res["long_run"]:
            stats["long_run"] += 1
        if res["all_ok"]:
            stats["passed"] += 1

    return stats


# ==============================================================================
# 3. NIST SP 800-22 CORE SUITE
# ==============================================================================

def bytes_to_bits(data: bytes) -> list[int]:
    bits = []
    for b in data:
        bits.extend((
            (b >> 7) & 1, (b >> 6) & 1, (b >> 5) & 1, (b >> 4) & 1,
            (b >> 3) & 1, (b >> 2) & 1, (b >> 1) & 1, b & 1,
        ))
    return bits


def nist_frequency_monobit(bits: list[int]) -> float:
    """2.1 Frequency (Monobit) Test."""
    n = len(bits)
    s = sum(1 if b == 1 else -1 for b in bits)
    s_obs = abs(s) / math.sqrt(n)
    return math.erfc(s_obs / math.sqrt(2.0))


def nist_block_frequency(bits: list[int], m: int = 128) -> float:
    """2.2 Frequency Test within a Block."""
    n = len(bits)
    num_blocks = n // m
    chi2 = 0.0
    for i in range(num_blocks):
        block_ones = sum(bits[i * m : (i + 1) * m])
        pi = block_ones / m
        chi2 += (pi - 0.5) ** 2
    chi2 *= 4.0 * m
    return igamc(num_blocks / 2.0, chi2 / 2.0)


def nist_runs(bits: list[int]) -> float:
    """2.3 Runs Test."""
    n = len(bits)
    pi = sum(bits) / n
    tau = 2.0 / math.sqrt(n)
    if abs(pi - 0.5) >= tau:
        return 0.0
    v_obs = 1
    for i in range(n - 1):
        if bits[i] != bits[i + 1]:
            v_obs += 1
    num = abs(v_obs - 2.0 * n * pi * (1.0 - pi))
    den = 2.0 * math.sqrt(2.0 * n) * pi * (1.0 - pi)
    return math.erfc(num / den)


def nist_longest_run_ones(bits: list[int]) -> float:
    """2.4 Test for the Longest Run of Ones in a Block."""
    n = len(bits)
    if n < 750000:
        m = 128
        k = 5
        v_bounds = [4, 5, 6, 7, 8, 9]
        probs = [0.1174035788, 0.242955959, 0.249363483, 0.17517706, 0.102701071, 0.112398847]
    else:
        m = 10000
        k = 6
        v_bounds = [10, 11, 12, 13, 14, 15, 16]
        probs = [0.0882, 0.2092, 0.2483, 0.1933, 0.1208, 0.0675, 0.0727]

    num_blocks = n // m
    freq = [0] * (k + 1)

    for i in range(num_blocks):
        max_run = 0
        cur_run = 0
        for b in bits[i * m : (i + 1) * m]:
            if b == 1:
                cur_run += 1
                if cur_run > max_run:
                    max_run = cur_run
            else:
                cur_run = 0

        if max_run <= v_bounds[0]:
            freq[0] += 1
        elif max_run >= v_bounds[-1]:
            freq[k] += 1
        else:
            freq[max_run - v_bounds[0]] += 1

    chi2 = sum(((freq[i] - num_blocks * probs[i]) ** 2) / (num_blocks * probs[i]) for i in range(k + 1))
    return igamc(k / 2.0, chi2 / 2.0)


def nist_cumulative_sums(bits: list[int]) -> tuple[float, float]:
    """2.13 Cumulative Sums (Cusum) Test (Forward & Backward)."""
    n = len(bits)

    def _cusum_p(seq: list[int]) -> float:
        s = 0
        z = 0
        for b in seq:
            s += 1 if b == 1 else -1
            if abs(s) > z:
                z = abs(s)
        if z == 0:
            return 1.0

        sqrt_n = math.sqrt(n)
        sum1 = 0.0
        start1 = int((-n / z + 1) / 4)
        end1 = int((n / z - 1) / 4)
        for k in range(start1, end1 + 1):
            t1 = ((4 * k + 1) * z) / sqrt_n
            t2 = ((4 * k - 1) * z) / sqrt_n
            sum1 += 0.5 * (math.erf(t1 / math.sqrt(2.0)) - math.erf(t2 / math.sqrt(2.0)))

        sum2 = 0.0
        start2 = int((-n / z - 3) / 4)
        end2 = int((n / z - 1) / 4)
        for k in range(start2, end2 + 1):
            t1 = ((4 * k + 3) * z) / sqrt_n
            t2 = ((4 * k + 1) * z) / sqrt_n
            sum2 += 0.5 * (math.erf(t1 / math.sqrt(2.0)) - math.erf(t2 / math.sqrt(2.0)))

        p = 1.0 - sum1 + sum2
        return max(0.0, min(1.0, p))

    p_fwd = _cusum_p(bits)
    p_rev = _cusum_p(list(reversed(bits)))
    return p_fwd, p_rev


def nist_serial(bits: list[int], m: int = 4) -> tuple[float, float]:
    """2.11 Serial Test (m = 4 bits)."""
    n = len(bits)
    ext = bits + bits[: m - 1]

    def _psi2(length: int) -> float:
        if length == 0:
            return 0.0
        counts = [0] * (1 << length)
        mask = (1 << length) - 1
        val = 0
        for i in range(length - 1):
            val = ((val << 1) | ext[i]) & mask
        for i in range(length - 1, n + length - 1):
            val = ((val << 1) | ext[i]) & mask
            counts[val] += 1
        return ((1 << length) / n) * sum(c * c for c in counts) - n

    psi_m = _psi2(m)
    psi_m1 = _psi2(m - 1)
    psi_m2 = _psi2(m - 2)

    del1 = psi_m - psi_m1
    del2 = psi_m - 2.0 * psi_m1 + psi_m2

    p1 = igamc(1 << (m - 2), del1 / 2.0)
    p2 = igamc(1 << (m - 3), del2 / 2.0)
    return p1, p2


def run_nist_suite(data: bytes) -> dict:
    # Cap at 250,000 bytes (2,000,000 bits) for fast pure-Python execution
    sample = data[:250000]
    bits = bytes_to_bits(sample)

    p_mono = nist_frequency_monobit(bits)
    p_block = nist_block_frequency(bits, m=128)
    p_runs = nist_runs(bits)
    p_lrun = nist_longest_run_ones(bits)
    p_cusum_f, p_cusum_b = nist_cumulative_sums(bits)
    p_ser1, p_ser2 = nist_serial(bits, m=4)

    tests = {
        "Frequency (Monobit)": p_mono,
        "Block Frequency (M=128)": p_block,
        "Runs Test": p_runs,
        "Longest Run of Ones": p_lrun,
        "Cumulative Sums (Fwd)": p_cusum_f,
        "Cumulative Sums (Rev)": p_cusum_b,
        "Serial Test (Delta 1)": p_ser1,
        "Serial Test (Delta 2)": p_ser2,
    }
    return {"bits_tested": len(bits), "results": tests}


# ==============================================================================
# 4. BIT LAG AUTOCORRELATION
# ==============================================================================

def run_autocorrelation(data: bytes, max_lag: int = 32) -> dict:
    """Check bit autocorrelation across lags 1..max_lag."""
    bits = bytes_to_bits(data[:100000])
    n = len(bits)
    # 99.9% confidence bound for white noise: +/- 3.29 / sqrt(N)
    threshold = 3.29 / math.sqrt(n)
    max_corr = 0.0
    worst_lag = 1

    for lag in range(1, max_lag + 1):
        matches = 0
        limit = n - lag
        for i in range(limit):
            if bits[i] == bits[i + lag]:
                matches += 1
        corr = (2.0 * matches - limit) / limit
        if abs(corr) > abs(max_corr):
            max_corr = corr
            worst_lag = lag

    return {
        "bits_tested": n,
        "max_lag": max_lag,
        "max_corr": max_corr,
        "worst_lag": worst_lag,
        "threshold": threshold,
        "pass": abs(max_corr) < threshold,
    }


# ==============================================================================
# MAIN PIPELINE AND REPORT OUTPUT
# ==============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Conditioned TRNG entropy validation suite (OPNsense / FreeBSD)"
    )
    parser.add_argument("-d", "--device", default="/dev/trng_esp", help="UART device (default: /dev/trng_esp)")
    parser.add_argument("-b", "--baud", type=int, default=115200, help="UART baud rate (default: 115200)")
    parser.add_argument("-n", "--bytes", type=int, default=250000, help="Sample size in bytes (default: 250000)")
    parser.add_argument("-f", "--file", help="Read binary data from file instead of UART")
    parser.add_argument("--no-service", action="store_true", help="Do not stop/start esp_trng service")
    args = parser.parse_args()

    print("=" * 74)
    print("  OPNsense ESP8266 TRNG -- Conditioned Entropy Diagnostics (IID)")
    print("=" * 74)

    service_stopped = False
    try:
        if args.file:
            print(f"[*] Loading data from file: {args.file}")
            with open(args.file, "rb") as f:
                data = f.read(args.bytes) if args.bytes > 0 else f.read()
            elapsed = 0.0
        else:
            if not args.no_service:
                print("[*] Stopping esp_trng service via configctl...")
                service_stopped = service_control("stop")
                if service_stopped:
                    print("    Service stopped.")
                else:
                    print("    Warning: could not stop service (may not be running).")

            print(f"[*] Capturing {args.bytes} bytes from {args.device} @ {args.baud} baud...")
            data, elapsed = capture_bytes(args.device, args.baud, args.bytes)

        n = len(data)
        if n < 2500:
            print(f"[!] Error: insufficient data ({n} bytes). Minimum required is 2500 bytes.")
            sys.exit(1)

        speed = (n / elapsed) if elapsed > 0 else 0.0
        elapsed_str = format_duration(elapsed)
        print(f"\n[+] Captured: {n:,} bytes ({n * 8:,} bits) in {elapsed_str} ({speed:.1f} B/s)")

        # 1. ENT
        print("\n" + "-" * 74)
        print("1. ENT TEST SUITE (Byte Stream Uniformity & Randomness)")
        print("-" * 74)
        ent = run_ent_suite(data)
        ent_status = "PASS" if ent["pass"] else "WARN"
        print(f"  Shannon Entropy         : {ent['entropy']:.6f} bits/byte   (min: {ent['entropy_threshold']:.6f})")
        print(f"  Chi-Square Distribution : {ent['chi2']:.2f} (p = {ent['chi2_p']:.4f})   (target p: 0.01 .. 0.99)")
        print(f"  Arithmetic Mean         : {ent['mean']:.4f}            (ideal: 127.5000)")
        print(f"  Monte Carlo Pi Estimate : {ent['pi_est']:.6f} (error {ent['pi_err_pct']:.3f}%)")
        print(f"  Serial Correlation (B)  : {ent['scc']:+.6f}          (ideal: 0.000000)")
        print(f"  ENT Summary             : [{ent_status}]")

        # 2. FIPS 140-2
        print("\n" + "-" * 74)
        print("2. FIPS 140-2 STANDARD (20,000-bit / 2,500-byte Blocks)")
        print("-" * 74)
        fips = run_fips_suite(data)
        tot = fips["total"]
        fips_rate = (fips["passed"] / tot * 100.0) if tot > 0 else 0.0
        fips_status = "PASS" if fips_rate >= 99.0 else "FAIL"
        print(f"  Blocks Tested           : {tot}")
        print(f"  Monobit Test            : {fips['monobit']}/{tot}")
        print(f"  Poker Test              : {fips['poker']}/{tot}")
        print(f"  Runs Test               : {fips['runs']}/{tot}")
        print(f"  Long Runs Test (<26)    : {fips['long_run']}/{tot}")
        print(f"  FIPS 140-2 Pass Rate    : {fips['passed']}/{tot} ({fips_rate:.2f}%) -> [{fips_status}]")

        # 3. NIST SP 800-22
        print("\n" + "-" * 74)
        print("3. NIST SP 800-22 CORE TESTS (Pass threshold: p-value >= 0.01)")
        print("-" * 74)
        nist = run_nist_suite(data)
        print(f"  Sample Size Analyzed    : {nist['bits_tested']:,} bits")
        nist_all_ok = True
        for name, pval in nist["results"].items():
            ok = pval >= 0.01
            if not ok:
                nist_all_ok = False
            mark = "PASS" if ok else "FAIL"
            print(f"  {name:<24}: p = {pval:.6f}  [{mark}]")
        nist_status = "PASS" if nist_all_ok else "FAIL"

        # 4. Autocorrelation
        print("\n" + "-" * 74)
        print("4. BIT LAG AUTOCORRELATION (Lags 1..32)")
        print("-" * 74)
        ac = run_autocorrelation(data, max_lag=32)
        ac_status = "PASS" if ac["pass"] else "FAIL"
        print(f"  Max |Correlation|       : {ac['max_corr']:+.6f} (at lag {ac['worst_lag']} bits)")
        print(f"  99.9% Confidence Bound  : +/-{ac['threshold']:.6f}")
        print(f"  Autocorrelation Summary : [{ac_status}]")

        # OVERALL VERDICT (advisory: distinguish single marginal flag from systemic failure)
        print("\n" + "=" * 74)
        flags = []
        if not (0.001 <= ent["chi2_p"] <= 0.999):
            flags.append(f"ENT chi2 (p={ent['chi2_p']:.4f})")
        if abs(ent["scc"]) >= 0.01:
            flags.append(f"ENT SCC ({ent['scc']:+.4f})")
        nist_fails = [(n, p) for n, p in nist["results"].items() if p < 0.01]
        flags.extend(f"NIST {n} (p={p:.6f})" for n, p in nist_fails)
        if fips_rate < 99.0:
            flags.append(f"FIPS {fips['passed']}/{tot}")
        if not ac["pass"]:
            flags.append(f"Autocorr ({ac['max_corr']:+.6f})")

        if not flags:
            verdict = "PASS -- Conditioned stream matches cryptographic IID white noise"
        elif len(flags) == 1:
            verdict = f"PASS (advisory) -- 1 marginal flag: {flags[0]}"
            verdict += "\n    (expected ~1 in 10 runs even for a perfect RNG; re-run to confirm)"
        else:
            verdict = f"FAIL -- {len(flags)} anomalies: {', '.join(flags)}"
        print(f"  OVERALL VERDICT: {verdict}")
        print("=" * 74)

    except KeyboardInterrupt:
        print("\n\n[!] Interrupted by user (Ctrl+C). Aborting test.")
        sys.exit(130)

    finally:
        if service_stopped:
            print("\n[*] Restarting esp_trng service...")
            if service_control("start"):
                print("    Service restarted.")
            else:
                print("    [!] Warning: failed to restart esp_trng automatically!")


if __name__ == "__main__":
    main()
