"""
Plot Fig. 5 - Fig. 8 from results/summary.csv (mean over seeds,
shaded band = 95% confidence interval).

  Fig. 5  Acceptance ratio vs offered load
  Fig. 6  System power (Real and Ideal) vs offered load
  Fig. 7  System power (Real and Ideal) vs utilization
  Fig. 8  Hourly downtime of an SFC vs offered load

Usage:
    python plot_paper_results.py
    python plot_paper_results.py --input results/summary.csv --outdir results
"""

import argparse
import csv
import os
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


STRATEGIES = ["Cloud", "Edge-cloud", "Edge-cloud + EO"]
LABEL = {"Cloud": "Cloud", "Edge-cloud": "Edge-cloud",
         "Edge-cloud + EO": "Edge-cloud+EO"}
REAL = {"Cloud": dict(color="#bcbd22", marker="^"),
        "Edge-cloud": dict(color="#c71585", marker=">"),
        "Edge-cloud + EO": dict(color="#17becf", marker="s")}
IDEAL = {"Cloud": dict(color="blue", marker="*"),
         "Edge-cloud": dict(color="red", marker="v"),
         "Edge-cloud + EO": dict(color="green", marker="o")}


def load(path):
    data = defaultdict(lambda: defaultdict(list))
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            d = data[row["strategy"]]
            for key, value in row.items():
                if key != "strategy":
                    d[key].append(float(value))
    return data


def line(ax, x, d, metric, style, label, xerr_metric=None):
    y = d[f"{metric}_mean"]
    ci = d[f"{metric}_ci95"]
    ax.plot(x, y, label=label, linewidth=1.5, markersize=6, **style)
    ax.fill_between(x, [a - b for a, b in zip(y, ci)],
                    [a + b for a, b in zip(y, ci)],
                    color=style["color"], alpha=0.15, linewidth=0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="results/summary.csv")
    parser.add_argument("--outdir", default="results")
    args = parser.parse_args()

    data = load(args.input)
    n_seeds = int(data[STRATEGIES[0]]["n_seeds"][0])
    os.makedirs(args.outdir, exist_ok=True)

    figs = {}
    for name in ("fig5", "fig6", "fig7", "fig8"):
        figs[name] = plt.subplots(figsize=(5.2, 3.9), constrained_layout=True)

    for s in STRATEGIES:
        d = data[s]
        load_pct = d["offered_load_pct"]
        util_pct = [100 * u for u in d["utilization_mean"]]

        line(figs["fig5"][1], load_pct, d, "acceptance_ratio", REAL[s], LABEL[s])
        for key, x in (("fig6", load_pct), ("fig7", util_pct)):
            ax = figs[key][1]
            line(ax, x, d, "real_power_kw", REAL[s], LABEL[s])
            line(ax, x, d, "ideal_power_kw", IDEAL[s], LABEL[s] + " Ideal")
        line(figs["fig8"][1], load_pct, d, "downtime_per_sfc_s", REAL[s],
             LABEL[s])

    titles = {
        "fig5": ("Offered Load (%)", "Acceptance Ratio"),
        "fig6": ("Offered Load (%)", "System power (kW)"),
        "fig7": ("Utilization (%)", "System power (kW)"),
        "fig8": ("Offered Load (%)", "Downtime per SFC (s)"),
    }
    for name, (fig, ax) in figs.items():
        xlabel, ylabel = titles[name]
        ax.set(xlabel=xlabel, ylabel=ylabel)
        ax.grid(True, alpha=0.4)
        ax.legend(fontsize=8)
        ax.set_title(f"mean of {n_seeds} seeds, band = 95% CI", fontsize=8)
        if name == "fig8":
            ax.ticklabel_format(axis="y", style="sci", scilimits=(2, 2))
        fig.savefig(os.path.join(args.outdir, f"{name}.png"), dpi=200)

    # one 2x2 overview, same layout as before
    fig, axes = plt.subplots(2, 2, figsize=(12, 9), constrained_layout=True)
    for ax, name in zip(axes.flat, ("fig5", "fig7", "fig6", "fig8")):
        src = figs[name][1]
        for l in src.get_lines():
            ax.plot(l.get_xdata(), l.get_ydata(), label=l.get_label(),
                    color=l.get_color(), marker=l.get_marker(),
                    linewidth=1.5, markersize=6)
        for coll in src.collections:
            for path in coll.get_paths():
                ax.fill(path.vertices[:, 0], path.vertices[:, 1],
                        color=coll.get_facecolor()[0], linewidth=0)
        ax.set(xlabel=src.get_xlabel(), ylabel=src.get_ylabel(),
               title=f"Fig. {name[-1]}")
        ax.grid(True, alpha=0.4)
        ax.legend(fontsize=8)
    axes.flat[3].ticklabel_format(axis="y", style="sci", scilimits=(2, 2))
    fig.suptitle(f"Mean of {n_seeds} seeds (band = 95% CI)")
    out = os.path.join(args.outdir, "paper_figures.png")
    fig.savefig(out, dpi=200)
    print("Saved:", out, "and fig5..fig8.png in", args.outdir)


if __name__ == "__main__":
    main()
