#!/usr/bin/env python3
"""
I2S PLLI2S + prescaler calculator for STM32F4.

Full clock chain:
  f_I2SCLK = f_crystal / M * N / R          (PLLI2S)
  f_WS (sample rate) = f_I2SCLK / (P * D)  (I2S peripheral prescaler)

Where:
  P  = 2*I2SDIV + ODD   (I2S prescaler register, I2SDIV: 2..255, ODD: 0|1 -> P: 4..511)
  D  = 256              when MCKOE=1  (master clock output enabled, fixed oversampling)
  D  = 2 x bits         when MCKOE=0  (e.g. 64 for 32-bit stereo, 32 for 16-bit stereo)

PLLI2S parameters:
  M: 2..63  (step 1)
  N: 50..432 (step 1)
  R: 2..7   (step 1)

Usage:
  python i2s_pll_calc.py
  python i2s_pll_calc.py --crystal 25 --fs 16 --bits 32 --mckoe
  python i2s_pll_calc.py --crystal 25 --fs 48 --bits 32 --no-mckoe --top 5
"""

import argparse

# -- Constants -----------------------------------------------------------------
MAX_I2SCLK_HZ: int = 192_000_000   # PLLI2S max output for STM32F4
NUM_CHANNELS:  int = 2             # stereo (fixed)

M_RANGE = range(2, 64)             # 2..63
N_RANGE = range(50, 433)           # 50..432
R_RANGE = range(2, 8)              # 2..7

# PLLI2S VCO frequency limits (STM32F4 RM0383 / RM0390, section RCC)
# VCO input  = f_crystal / M  must be in [1 MHz .. 2 MHz]
# VCO output = VCO_in * N     must be in [100 MHz .. 432 MHz]
VCO_IN_MIN_HZ:  int = 1_000_000
VCO_IN_MAX_HZ:  int = 2_000_000
VCO_OUT_MIN_HZ: int = 100_000_000
VCO_OUT_MAX_HZ: int = 432_000_000

# I2S peripheral prescaler: P = 2*I2SDIV + ODD, I2SDIV in [2..255], ODD in {0,1}
P_MIN, P_MAX = 4, 511              # -> all integers 4..511

DEFAULT_TOP = 20


# -- Core search ---------------------------------------------------------------
def find_pll_settings(
    crystal_mhz: float,
    sample_rate_khz: float,
    bits: int,
    mckoe: bool,
    top_n: int = DEFAULT_TOP,
) -> None:
    crystal_hz = crystal_mhz * 1_000_000
    target_fs  = sample_rate_khz * 1_000   # Hz

    # D: fixed frame divisor for the I2S peripheral prescaler
    d = 256 if mckoe else (NUM_CHANNELS * bits)

    print(f"\n{'-'*88}")
    print(f"  Crystal      : {crystal_mhz} MHz")
    print(f"  Sample rate  : {sample_rate_khz} kHz  ->  target = {target_fs:.1f} Hz")
    print(f"  Bit depth    : {bits} bit")
    if mckoe:
        print(f"  MCKOE        : ON  (D = 256, fixed oversampling)")
    else:
        print(f"  MCKOE        : OFF (D = {d} = 2 x {bits} bit)")
    print(f"  Formula      : f_WS = f_I2SCLK / (P x {d}),  P = 2*I2SDIV + ODD")
    print(f"  Max I2SCLK   : {MAX_I2SCLK_HZ / 1e6:.0f} MHz")
    print(f"  VCO input    : {VCO_IN_MIN_HZ/1e6:.0f}–{VCO_IN_MAX_HZ/1e6:.0f} MHz  (= crystal / M)")
    print(f"  VCO output   : {VCO_OUT_MIN_HZ/1e6:.0f}–{VCO_OUT_MAX_HZ/1e6:.0f} MHz  (= VCO_in × N)")
    print(f"{'-'*88}\n")

    results = []

    for m in M_RANGE:
        vco_in = crystal_hz / m
        if not (VCO_IN_MIN_HZ <= vco_in <= VCO_IN_MAX_HZ):
            continue
        for n in N_RANGE:
            vco_out = vco_in * n
            if not (VCO_OUT_MIN_HZ <= vco_out <= VCO_OUT_MAX_HZ):
                continue
            for r in R_RANGE:
                f_i2sclk = vco_out / r
                if f_i2sclk > MAX_I2SCLK_HZ:
                    continue

                # Ideal (real) prescaler for this f_I2SCLK
                ideal_p = f_i2sclk / (target_fs * d)

                # Try floor and ceiling -- both are candidate integer prescalers
                for p in (int(ideal_p), int(ideal_p) + 1):
                    if not (P_MIN <= p <= P_MAX):
                        continue

                    i2sdiv = p // 2
                    odd    = p % 2
                    # I2SDIV must be in 2..255
                    if not (2 <= i2sdiv <= 255):
                        continue

                    f_ws_real = f_i2sclk / (p * d)
                    dev_pct   = abs(f_ws_real - target_fs) / target_fs * 100

                    # Sort key: (deviation ASC, f_I2SCLK DESC -- prefer higher clock)
                    results.append((dev_pct, -f_i2sclk, m, n, r, i2sdiv, odd,
                                    f_i2sclk, f_ws_real))

    if not results:
        print("No valid combinations found.")
        return

    results.sort(key=lambda x: (round(x[0], 8), x[1]))

    hdr = (f"{'#':>3}  {'M':>3}  {'N':>4}  {'R':>3}  "
           f"{'I2SDIV':>6}  {'ODD':>3}  "
           f"{'f_I2SCLK, MHz':>14}  {'f_WS, Hz':>11}  {'Deviation':>12}")
    sep = "-" * len(hdr)
    print(hdr)
    print(sep)

    seen  = set()
    count = 0
    for dev, neg_f, m, n, r, i2sdiv, odd, f_i2sclk, f_ws in results:
        key = (m, n, r, i2sdiv, odd)
        if key in seen:
            continue
        seen.add(key)

        print(f"{count+1:>3}  {m:>3}  {n:>4}  {r:>3}  "
              f"{i2sdiv:>6}  {odd:>3}  "
              f"{f_i2sclk/1e6:>14.6f}  {f_ws:>11.4f}  {dev:>11.6f}%")
        count += 1
        if count >= top_n:
            break

    print()


# -- Interactive helpers --------------------------------------------------------
def _prompt_float(prompt):
    while True:
        try:
            return float(input(prompt).strip())
        except ValueError:
            print("  Please enter a valid number.")


def _prompt_int(prompt):
    while True:
        try:
            return int(input(prompt).strip())
        except ValueError:
            print("  Please enter a valid integer.")


def _prompt_bool(prompt):
    while True:
        ans = input(prompt).strip().lower()
        if ans in ("y", "yes", "1", "true"):
            return True
        if ans in ("n", "no", "0", "false", ""):
            return False
        print("  Please enter y or n.")


# -- Entry point ----------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Find optimal PLLI2S + I2S prescaler settings for STM32F4.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--crystal", type=float, metavar="MHz",
                        help="HSE crystal frequency in MHz (e.g. 25)")
    parser.add_argument("--fs",      type=float, metavar="kHz",
                        help="Sample rate in kHz (e.g. 16)")
    parser.add_argument("--bits",    type=int,
                        help="Bit depth per channel (e.g. 16 or 32)")
    parser.add_argument("--mckoe",   dest="mckoe", action="store_true",  default=None,
                        help="Master clock output enabled (I2S peripheral uses x256 oversampling)")
    parser.add_argument("--no-mckoe", dest="mckoe", action="store_false",
                        help="Master clock output disabled (default)")
    parser.add_argument("--top",     type=int, default=DEFAULT_TOP,
                        help=f"Number of top results to display (default: {DEFAULT_TOP})")
    args = parser.parse_args()

    crystal = args.crystal or _prompt_float("Crystal frequency (MHz) [e.g. 25]:  ")
    fs      = args.fs      or _prompt_float("Sample rate      (kHz) [e.g. 16]:   ")
    bits    = args.bits    or _prompt_int  ("Bit depth              [e.g. 32]:   ")
    if args.mckoe is None:
        mckoe = _prompt_bool               ("MCKOE enabled?         [y/N]:       ")
    else:
        mckoe = args.mckoe

    find_pll_settings(crystal, fs, bits, mckoe, args.top)


if __name__ == "__main__":
    main()
