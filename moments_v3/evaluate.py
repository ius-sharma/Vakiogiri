"""
Score moment engines against creator-marked moments.

Test set (JSON):
[
  {"url": "https://www.youtube.com/watch?v=...", "target_duration": 45,
   "moments": [{"t": "12:34", "note": "1v4 clutch"}, {"t": "1:02:10", "note": "rage"}]}
]

Run on the server (uses Gemini quota for v3: 1-2 requests per video):
    cd ~/Vakiogiri && venv/bin/python -m moments_v3.evaluate testset.json --engines v2,v3

Metrics, counted in each engine's top 5:
- recall: share of creator moments covered by a suggestion (within +-15 s of its clip)
- precision: share of suggestions that cover at least one creator moment
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

TOLERANCE_S = 15.0
TOP_N = 5


def to_sec(v):
    if isinstance(v, (int, float)):
        return float(v)
    sec = 0.0
    for p in str(v).strip().split(":"):
        sec = sec * 60 + float(p)
    return sec


def covers(m, t):
    return m["start"] - TOLERANCE_S <= t <= m["end"] + TOLERANCE_S


def run_engine(name, url, target, max_moments):
    if name == "v3":
        from moments_v3 import discover_moments_v3
        return discover_moments_v3(url, target_duration=target, max_moments=max_moments)
    from gemini_moments_discoverer import discover_viral_moments_gemini
    return discover_viral_moments_gemini(url, target_duration=target, max_moments=max_moments)


def score(moments, truth):
    top = sorted(moments, key=lambda m: m.get("score", m.get("virality_score", 0)), reverse=True)[:TOP_N]
    hit_truth = sum(1 for t in truth if any(covers(m, t) for m in top))
    hit_sugg = sum(1 for m in top if any(covers(m, t) for t in truth))
    return hit_truth, len(truth), hit_sugg, len(top)


def main():
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("testset")
    ap.add_argument("--engines", default="v2,v3")
    ap.add_argument("--max-moments", type=int, default=8)
    args = ap.parse_args()
    with open(args.testset, encoding="utf-8") as f:
        cases = json.load(f)
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    totals = {e: [0, 0, 0, 0] for e in engines}

    for case in cases:
        truth = [to_sec(m["t"]) for m in case.get("moments", [])]
        target = int(case.get("target_duration", 45))
        print(f"\n{case['url']}  ({len(truth)} creator moments)")
        for e in engines:
            t0 = time.time()
            try:
                moments = run_engine(e, case["url"], target, args.max_moments).get("moments", [])
            except Exception as err:
                print(f"  {e}: failed ({err})")
                moments = []
            ht, nt, hs, ns = score(moments, truth)
            for i, v in enumerate((ht, nt, hs, ns)):
                totals[e][i] += v
            print(f"  {e}: recall {ht}/{nt}, precision {hs}/{ns}, {time.time() - t0:.0f}s")

    print("\nTOTAL (top 5)")
    for e, (ht, nt, hs, ns) in totals.items():
        r = ht / nt if nt else 0.0
        p = hs / ns if ns else 0.0
        print(f"  {e}: recall {r:.0%} ({ht}/{nt}), precision {p:.0%} ({hs}/{ns})")


if __name__ == "__main__":
    main()
