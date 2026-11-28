"""
Run fastsim for many seeds x 3 strategies in parallel and write:

  results/runs.csv     one row per (seed, strategy, hour)
  results/summary.csv  mean, std and 95% CI over seeds

Only the 10 arrival hours (10% -> 100% offered load) are simulated;
there is no drain phase after hour 10.

Usage:
    py -3.14 run_seeds.py                 # seeds 0..9
    py -3.14 run_seeds.py --seeds 20      # seeds 0..19
"""

import argparse
import csv
import math
import os
import time
from concurrent.futures import ProcessPoolExecutor
from statistics import mean, stdev

from config import ARRIVALS_PER_HOUR, OFFERED_LOADS
from fastsim import FastSimulation, POLICIES
from topology import build_topology
from workload import generate_requests

# Student t, 97.5% quantile, df = n - 1 (n <= 31).
T975 = [float("nan"), 12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365,
        2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131, 2.120,
        2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060,
        2.056, 2.052, 2.048, 2.045, 2.042]

def t975(df):
    """97.5% Student-t quantile: table up to df=30, Cornish-Fisher above."""
    if df < len(T975):
        return T975[df]
    z = 1.959964
    return (z + (z**3 + z) / (4 * df)
            + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2))


METRICS = ["acceptance_ratio", "utilization", "ideal_power_kw",
           "reconfig_power_kw", "real_power_kw", "downtime_per_sfc_s",
           "downtime_total_s", "mean_cloud_cnfs", "mean_active_servers",
           "cold_starts"]


def run_one(job):
    seed, policy = job
    _, _, _, cameras = build_topology()
    requests = generate_requests(cameras, ARRIVALS_PER_HOUR, seed=seed)
    started = time.time()
    rows = FastSimulation(policy).run(requests, len(ARRIVALS_PER_HOUR))
    for row in rows:
        row["seed"] = seed
        row["offered_load_pct"] = round(100 * OFFERED_LOADS[row["hour"] - 1])
    return seed, policy, time.time() - started, rows


def write_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def summarize(rows):
    groups = {}
    for row in rows:
        groups.setdefault((row["strategy"], row["hour"]), []).append(row)

    summary = []
    for policy in POLICIES:
        for hour in range(1, len(ARRIVALS_PER_HOUR) + 1):
            group = groups[(policy, hour)]
            out = {"strategy": policy, "hour": hour,
                   "offered_load_pct": group[0]["offered_load_pct"],
                   "n_seeds": len(group)}
            for metric in METRICS:
                values = [r[metric] for r in group
                          if not math.isnan(r[metric])]
                n = len(values)
                m = mean(values) if n else float("nan")
                s = stdev(values) if n > 1 else 0.0
                t = t975(n - 1) if n > 1 else 0.0
                out[f"{metric}_mean"] = m
                out[f"{metric}_std"] = s
                out[f"{metric}_ci95"] = t * s / math.sqrt(n) if n > 1 else 0.0
            summary.append(out)
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--workers", type=int, default=os.cpu_count())
    parser.add_argument("--outdir", default="results")
    args = parser.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    jobs = [(seed, policy) for seed in range(args.seeds)
            for policy in POLICIES]

    started = time.time()
    all_rows = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for seed, policy, elapsed, rows in pool.map(run_one, jobs):
            print(f"seed {seed:2d} {policy:16s} {elapsed:6.1f} s", flush=True)
            all_rows.extend(rows)

    all_rows.sort(key=lambda r: (r["seed"], POLICIES.index(r["strategy"]),
                                 r["hour"]))
    write_csv(os.path.join(args.outdir, "runs.csv"), all_rows)
    write_csv(os.path.join(args.outdir, "summary.csv"), summarize(all_rows))
    print(f"{len(jobs)} runs in {time.time() - started:.1f} s "
          f"-> {args.outdir}/runs.csv, {args.outdir}/summary.csv")


if __name__ == "__main__":
    main()
