#!/usr/bin/env python3
"""
sector_rotation_updater.py

Refreshes the Sector Rotation Dashboard for the website.

Pipeline:
  1. Download all available weekly closes for SPY + 11 sector ETFs via yfinance.
  2. Compute RS-Ratio and RS-Momentum (RRG methodology) per sector, twice:
     with a trailing 52-week z-score (default) and an expanding one. The page
     has a toggle to switch between them.
  3. Render the Jinja2 template with the data baked in (static_mode = True,
     so notes save to browser localStorage instead of a backend).
  4. Write the result to ../sector-rotation.html at the repo root.

Runs in two contexts:
  - GitHub Actions (.github/workflows/sector-rotation.yml) — every Sunday, automatic.
  - Manual:  cd live_website && python3 scripts/sector_rotation_updater.py

Paths are resolved relative to this file, so the script works from any cwd.
"""

import os
import sys
from datetime import date, datetime

import pandas as pd
import yfinance as yf
from jinja2 import Environment, FileSystemLoader, select_autoescape

# ── PATHS (repo-relative, so this works under GitHub Actions and locally) ──
SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT   = os.path.dirname(SCRIPT_DIR)
TEMPLATE    = "sector_rotation_template.html"
OUTPUT_HTML = os.path.join(REPO_ROOT, "sector-rotation.html")

# ── UNIVERSE ────────────────────────────────────────────────────────────────
BENCHMARK = "SPY"
SECTORS = {
    "XLB":  "Materials",
    "XLC":  "Communication Services",
    "XLE":  "Energy",
    "XLF":  "Financials",
    "XLI":  "Industrials",
    "XLK":  "Technology",
    "XLP":  "Consumer Staples",
    "XLRE": "Real Estate",
    "XLU":  "Utilities",
    "XLV":  "Health Care",
    "XLY":  "Consumer Discretionary",
}

QUADRANT_COLORS = {
    "LEADING":   "#00d4aa",
    "WEAKENING": "#c9a84c",
    "LAGGING":   "#e85d75",
    "IMPROVING": "#4a90e2",
    "UNKNOWN":   "#888888",
}


# ── CORE MATH ───────────────────────────────────────────────────────────────
def quadrant(rs_ratio, rs_mom):
    if rs_ratio is None or rs_mom is None or pd.isna(rs_ratio) or pd.isna(rs_mom):
        return "UNKNOWN"
    if rs_ratio >= 100 and rs_mom >= 100: return "LEADING"
    if rs_ratio >= 100 and rs_mom <  100: return "WEAKENING"
    if rs_ratio <  100 and rs_mom <  100: return "LAGGING"
    return "IMPROVING"


NORM_WINDOW = 52   # weeks — trailing window for the default RS z-score (1 year)


def normalize(series, window=NORM_WINDOW, scale=10.0, min_periods=20):
    """
    Z-score normalize each point using ONLY data up to and including that date
    (no lookahead bias), in one of two modes:

      window=N     → trailing N weeks   (the default, 52 — "rotation" view)
      window=None  → expanding: every week from the start of the series up to
                     that date        (the "long-run context" view)

    For each index i:
        w        = series.iloc[start : i+1].dropna()
                   where start = max(0, i-window+1), or 0 if window is None
        result_i = 100 + ((series.iloc[i] - w.mean()) / w.std()) * scale

    Why a rolling window rather than an expanding (all-history) one: a sector's
    price ratio vs SPY trends for years (e.g. SPY getting more tech-heavy, the
    2004–11 commodity boom in XLB). An all-history baseline anchors "100" to a
    stale regime, pinning sectors on one side of 100 for a decade. A 1-year
    window keeps 100 = "normal for now", which is what rotation needs.

    Until `window` weeks exist, the window grows from `min_periods` upward.
    Values before `min_periods` are NaN. If std == 0, returns 100.0.
    """
    if window is None:
        roll = series.expanding(min_periods=min_periods)
    else:
        roll = series.rolling(window, min_periods=min_periods)
    mean = roll.mean()
    std  = roll.std()
    z    = 100 + ((series - mean) / std) * scale
    return z.mask(std == 0, 100.0)


def compute_rrg(sector_close, spy_close, window=NORM_WINDOW):
    """
    Compute (RS-Ratio, RS-Momentum). `window` picks the z-score baseline:
    52 → trailing 52 weeks (default), None → expanding (all history to date).
    Either way, values at any historical date use only prior data.
    """
    aligned = pd.concat([sector_close, spy_close], axis=1).dropna()
    aligned.columns = ["sector", "spy"]
    ratio = aligned["sector"] / aligned["spy"]

    smoothed = ratio.rolling(10).mean()
    rs_ratio = normalize(smoothed, window=window, scale=10, min_periods=20)

    raw_mom  = rs_ratio - rs_ratio.shift(1)
    rs_mom   = normalize(raw_mom, window=window, scale=10, min_periods=20)
    rs_mom   = rs_mom.rolling(4).mean()

    return rs_ratio, rs_mom


# ── PRESENTATION HELPERS ────────────────────────────────────────────────────
def signal_for(prev_q, q):
    if not prev_q or prev_q == q:
        return (f"Holding {q}", "neutral")
    transitions = {
        ("IMPROVING", "LEADING"):   ("Entering LEADING",   "buy"),
        ("LAGGING",   "IMPROVING"): ("Entering IMPROVING", "watch"),
        ("LEADING",   "WEAKENING"): ("Entering WEAKENING", "trim"),
        ("WEAKENING", "LAGGING"):   ("Entering LAGGING",   "exit"),
    }
    return transitions.get((prev_q, q), (f"Moved to {q}", "neutral"))


def direction_arrow(history):
    if len(history) < 5:
        return "→"
    now, past = history[-1], history[-5]
    dr = now["rs_ratio"]    - past["rs_ratio"]
    dm = now["rs_momentum"] - past["rs_momentum"]
    if dr >= 0 and dm >= 0: return "↗"
    if dr >= 0 and dm <  0: return "↘"
    if dr <  0 and dm <  0: return "↙"
    return "↖"


def consecutive_weeks(history, current_q):
    n = 0
    for h in reversed(history):
        if quadrant(h["rs_ratio"], h["rs_momentum"]) == current_q:
            n += 1
        else:
            break
    return n


def market_regime(sector_quadrants):
    counts = {"LEADING": 0, "IMPROVING": 0, "WEAKENING": 0, "LAGGING": 0}
    for q in sector_quadrants:
        if q in counts:
            counts[q] += 1
    risk_on  = counts["LEADING"]  + counts["IMPROVING"]
    risk_off = counts["LAGGING"]  + counts["WEAKENING"]
    if risk_on  >= 5: return "Risk-On",  counts
    if risk_off >= 5: return "Risk-Off", counts
    return "Mixed", counts


# ── PIPELINE ────────────────────────────────────────────────────────────────
def fetch_and_compute():
    tickers = [BENCHMARK] + list(SECTORS.keys())
    print(f"[{datetime.now():%H:%M:%S}] Downloading {len(tickers)} tickers...")

    raw = yf.download(
        tickers, period="max", interval="1wk",
        auto_adjust=True, progress=False,
        group_by="ticker", threads=True,
    )

    closes = {}
    for t in tickers:
        try:
            series = raw[t]["Close"].dropna() if hasattr(raw.columns, "levels") else raw["Close"].dropna()
            if len(series) >= 20:
                closes[t] = series
            else:
                print(f"  WARN: {t} only {len(series)} bars, skipping")
        except Exception as e:
            print(f"  WARN: {t} fetch failed: {e}")

    if BENCHMARK not in closes:
        print(f"FATAL: benchmark {BENCHMARK} unavailable")
        sys.exit(1)

    spy = closes[BENCHMARK]
    output = {
        "last_updated": date.today().isoformat(),
        "benchmark":    BENCHMARK,
        "sectors":      {},
    }

    for ticker, name in SECTORS.items():
        if ticker not in closes:
            continue
        try:
            rs_ratio, rs_mom = compute_rrg(closes[ticker], spy, window=NORM_WINDOW)
            rs_ratio_x, rs_mom_x = compute_rrg(closes[ticker], spy, window=None)
            # Both modes need the same 20-week warm-up, so their valid dates
            # line up exactly; dropna on all four keeps them in lockstep.
            combined = pd.DataFrame({
                "rs_ratio": rs_ratio, "rs_momentum": rs_mom,
                "rs_ratio_x": rs_ratio_x, "rs_momentum_x": rs_mom_x,
            }).dropna()
            if len(combined) < 5:
                print(f"  WARN: {ticker} insufficient data")
                continue
            cur = combined.iloc[-1]
            current = {"rs_ratio": round(float(cur.rs_ratio), 3),
                       "rs_momentum": round(float(cur.rs_momentum), 3)}
            q_now = quadrant(current["rs_ratio"], current["rs_momentum"])
            prev_q  = quadrant(*(combined.iloc[-2][["rs_ratio","rs_momentum"]])) if len(combined) >= 2 else None
            prior_q = quadrant(*(combined.iloc[-5][["rs_ratio","rs_momentum"]])) if len(combined) >= 5 else None

            # Full history for the time-travel scrubber, as compact parallel
            # arrays (one entry per week):
            #   d  = dates
            #   r, m   = RS-Ratio / RS-Momentum, trailing 52-week baseline
            #   rx, mx = RS-Ratio / RS-Momentum, expanding baseline
            # The page expands these into per-mode history lists on load.
            r3 = lambda col: [round(float(v), 3) for v in combined[col]]
            output["sectors"][ticker] = {
                "name": name, "current": current,
                "quadrant": q_now, "prev_quadrant": prev_q, "prior_quadrant": prior_q,
                "d":  [idx.strftime("%Y-%m-%d") for idx in combined.index],
                "r":  r3("rs_ratio"),   "m":  r3("rs_momentum"),
                "rx": r3("rs_ratio_x"), "mx": r3("rs_momentum_x"),
            }
        except Exception as e:
            print(f"  WARN: {ticker} compute failed: {e}")

    if not output["sectors"]:
        print("FATAL: no sectors computed")
        sys.exit(1)
    return output


def history_list(s, expanding=False):
    """Rebuild [{date, rs_ratio, rs_momentum}, …] from a sector's compact arrays."""
    r, m = (s["rx"], s["mx"]) if expanding else (s["r"], s["m"])
    return [{"date": d, "rs_ratio": a, "rs_momentum": b} for d, a, b in zip(s["d"], r, m)]


def render_html(data):
    env = Environment(loader=FileSystemLoader(SCRIPT_DIR),
                      autoescape=select_autoescape(["html"]))
    tmpl = env.get_template(TEMPLATE)

    # Server-rendered first paint uses the default (52-week) baseline; the
    # page's JS recomputes every view from the arrays when the toggle flips.
    sectors_list = []
    for t, s in data["sectors"].items():
        sig_text, sig_kind = signal_for(s.get("prev_quadrant"), s["quadrant"])
        sectors_list.append({
            "ticker": t, "name": s["name"], "quadrant": s["quadrant"],
            "rs_ratio":    s["current"]["rs_ratio"],
            "rs_momentum": s["current"]["rs_momentum"],
            "direction":   direction_arrow(history_list(s)),
            "signal_text": sig_text, "signal_kind": sig_kind,
            "color": QUADRANT_COLORS.get(s["quadrant"], "#888"),
            "note": "",
        })
    sectors_list.sort(key=lambda r: r["ticker"])

    regime, regime_counts = market_regime([s["quadrant"] for s in data["sectors"].values()])

    return tmpl.render(
        data=data, sectors=sectors_list,
        regime=regime, regime_counts=regime_counts,
        quadrant_colors=QUADRANT_COLORS, norm_window=NORM_WINDOW,
        error=None, static_mode=True,
    )


def quadrant_counts(data, expanding=False):
    counts = {"LEADING": 0, "IMPROVING": 0, "WEAKENING": 0, "LAGGING": 0}
    for s in data["sectors"].values():
        last = history_list(s, expanding)[-1]
        counts[quadrant(last["rs_ratio"], last["rs_momentum"])] += 1
    return counts


def main():
    data = fetch_and_compute()
    html = render_html(data)
    os.makedirs(os.path.dirname(OUTPUT_HTML), exist_ok=True)
    with open(OUTPUT_HTML, "w") as f:
        f.write(html)

    print()
    print(f"  Wrote {OUTPUT_HTML} ({os.path.getsize(OUTPUT_HTML)/1024:.1f} KB)")
    print(f"  As of: {data['last_updated']}  ·  Sectors: {len(data['sectors'])}")
    for label, exp in ((f"{NORM_WINDOW}-week ", False), ("Expanding", True)):
        c = quadrant_counts(data, exp)
        print(f"  {label}  Leading {c['LEADING']}  ·  Improving {c['IMPROVING']}  ·  "
              f"Weakening {c['WEAKENING']}  ·  Lagging {c['LAGGING']}")


if __name__ == "__main__":
    main()
