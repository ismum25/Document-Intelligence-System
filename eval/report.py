"""Write eval/report.md (tables) and eval/report-assets/*.png (charts) from a run's results:
`python -m eval.report [--results eval/results/latest.json]`."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Annotated, Any

import typer
from app.core.config import PriceEntry
from pydantic import TypeAdapter

from eval.labels import FIELDS
from eval.metrics import Report, compute

HERE = Path(__file__).parent


def _p(value: float | None) -> str:
    return "—" if value is None or (isinstance(value, float) and math.isnan(value)) else f"{value:.1%}"


def _s(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def charts(report: Report, assets: Path) -> list[str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    assets.mkdir(parents=True, exist_ok=True)
    made = []
    splits = sorted(report.by_split)
    if splits and not any(m.startswith("fake/") for m in report.models):  # stand-in: no accuracy
        fig, ax = plt.subplots(figsize=(8, 3.6))
        width = 0.8 / len(splits)
        for i, split in enumerate(splits):
            acc = report.by_split[split]["field_accuracy"]
            ax.bar([x + i * width for x in range(len(FIELDS))], [acc.get(f, 0) for f in FIELDS],
                   width=width, label=split, color=["#2E6B4F", "#A15C07", "#5B6472"][i % 3])  # fmt: skip
        ax.set_xticks([x + width * (len(splits) - 1) / 2 for x in range(len(FIELDS))])
        ax.set_xticklabels([f.replace("_", " ") for f in FIELDS], rotation=25, ha="right", fontsize=8)
        ax.set_ylim(0, 1)
        ax.set_ylabel("accuracy")
        ax.legend(fontsize=8, frameon=False)
        ax.spines[["top", "right"]].set_visible(False)
        fig.tight_layout()
        fig.savefig(assets / "field_accuracy.png", dpi=120)
        plt.close(fig)
        made.append("field_accuracy.png")
    if report.timing:
        fig, ax = plt.subplots(figsize=(6, 3))
        names = list(report.timing)
        ax.barh(
            names,
            [report.timing[n]["p50_s_per_page"] or 0 for n in names],
            color="#1D2430",
            label="p50",
        )
        ax.barh(names, [report.timing[n]["p95_s_per_page"] or 0 for n in names], color="#5B6472",
                alpha=0.35, label="p95")  # fmt: skip
        ax.set_xlabel("worker seconds per page")
        ax.legend(fontsize=8, frameon=False)
        ax.spines[["top", "right"]].set_visible(False)
        fig.tight_layout()
        fig.savefig(assets / "time_per_page.png", dpi=120)
        plt.close(fig)
        made.append("time_per_page.png")
    return made


def render(report: Report, images: list[str], notes: list[str] | None = None) -> str:
    c = report.config
    lines = [
        "# Evaluation report",
        "",
        f"Run `{c['run_id']}` on {c['date']}, split `{c['split']}`, provider setting "
        f"`{c['provider_label']}`{' with Gemini forced down' if c.get('force_outage') else ''}, "
        f"dataset seed {c['dataset_seed']}, commit `{c.get('git_sha') or 'uncommitted'}`.",
        "",
        "Models that produced the results: " + (", ".join(f"`{m}` ({n})" for m, n in report.models.most_common()) or "none"),
        "",
        "Prompts: " + (", ".join(f"`{p}`" for p in report.prompts) or "none (ledger rows only)"),
        "",
    ]
    fake = any(m.startswith("fake/") for m in report.models)
    if fake:
        lines += [
            "> Run with the offline stand-in extractor, not an LLM: it measures file handling,",
            "> OCR, splitting, failure handling and speed. Extraction and rule scores would describe",
            "> the stand-in, so they are left out; model accuracy comes from `make eval PROVIDER=auto`.",
            "",
        ]
    for n in notes or []:
        lines += [f"> **Note:** {n}", ""]
    if "real" in report.by_split:
        lines += [
            "> `real` is public receipt photos (CC BY 4.0, `eval/dataset/real-public/`). Its first",
            "> run shaped prompt v2, so read it as a tuning score; `heldout` (synthetic, never used",
            "> for prompt changes) is the unbiased one.",
            "",
        ]
    if fake:
        lines += ["## Splitting", ""] + [
            f"- `{s}`: page ranges right for {_p(report.by_split[s]['segmentation_accuracy'])} of "
            f"{report.by_split[s]['invoices']} invoices" for s in sorted(report.by_split)
        ]  # fmt: skip
        return _processing(report, images, lines)
    lines += ["## Accuracy", "", "| | " + " | ".join(sorted(report.by_split)) + " |",
              "|---|" + "---|" * len(report.by_split)]  # fmt: skip
    rows = [
        ("Invoices", lambda s: str(s["invoices"])),
        ("Overall field accuracy", lambda s: _p(s["overall_field_accuracy"])),
        ("Document exact match (8 fields)", lambda s: _p(s["document_exact_match"])),
        ("Segmentation (page ranges right)", lambda s: _p(s["segmentation_accuracy"])),
        ("Line-item F1", lambda s: _p(s["line_item_f1"])),
        ("Abstention accuracy (truth null)", lambda s: _p(s["abstention_accuracy"])),
        ("Hallucination rate", lambda s: _p(s["hallucination_rate"])),
        ("Auto-approved invoices", lambda s: str(s["auto_approved"])),
        ("Auto-approve precision", lambda s: _p(s["auto_approve_precision"])),
    ]
    for title, fn in rows:
        lines.append(f"| {title} | " + " | ".join(fn(report.by_split[s]) for s in sorted(report.by_split)) + " |")
    lines += ["", "### Per field", "", "| Field | " + " | ".join(sorted(report.by_split)) + " |",
              "|---|" + "---|" * len(report.by_split)]  # fmt: skip
    for name in FIELDS:
        lines.append(f"| {name} | " + " | ".join(_p(report.by_split[s]["field_accuracy"].get(name))
                                               for s in sorted(report.by_split)) + " |")  # fmt: skip
    if "field_accuracy.png" in images:
        lines += ["", "![Field accuracy by split](report-assets/field_accuracy.png)"]
    seen = {code: r for code, r in sorted(report.rules.items()) if r["tp"] + r["fp"] + r["fn"]}
    if seen:  # rules only appear once a run contained the faults they look for
        lines += ["", "## Validation rules on injected faults", "",
                  "| Rule | TP | FP | FN | Precision | Recall |", "|---|---|---|---|---|---|"]  # fmt: skip
        for code, r in seen.items():
            lines.append(f"| {code} | {r['tp']} | {r['fp']} | {r['fn']} | {_p(r['precision'])} | {_p(r['recall'])} |")
    return _processing(report, images, lines)


def _processing(report: Report, images: list[str], lines: list[str]) -> str:
    o = report.outcomes
    done, broken = o["expected_failures_correct"]
    lines += ["", "## Processing", "",
              f"{o['documents']} documents: " + ", ".join(f"{k} {v}" for k, v in sorted(o["statuses"].items())) + ".",
              f"Success rate (excluding files built to fail): {_p(o['success_rate'])}."
              + (f" Broken files that failed with the expected code: {done} of {broken}." if broken else ""),
              "",
              f"Latency per document, upload to result (includes waiting in the queue behind the rest of the run): p50 {_s(o['doc_p50_s'], 1)} s, p95 {_s(o['doc_p95_s'], 1)} s. "
              f"Throughput: {_s(o['pages_per_minute'], 1)} pages/min on one development worker"
              + ("." if report.models and all(m.startswith(("fake/", "ledger")) for m in report.models)
                 else ", with the API calls paced for a free-tier key (see the README for production speed)."),
              "", "| Variant | Documents | p50 worker s/page | p95 worker s/page | p50 latency s/page |", "|---|---|---|---|---|"]  # fmt: skip
    for variant, t in report.timing.items():
        lines.append(
            f"| {variant} | {t['documents']} | {_s(t['p50_s_per_page'])} | {_s(t['p95_s_per_page'])} | {_s(t['p50_latency_s_per_page'])} |"
        )
    if "time_per_page.png" in images:
        lines += [
            "",
            "Worker seconds are the summed task run times (what one page costs a worker); latency adds queueing on the single dev worker.",
            "",
            "![Worker seconds per page by variant](report-assets/time_per_page.png)",
        ]
    if o["failures_by_code"]:
        lines += [
            "",
            "Failures by code: " + ", ".join(f"`{k}` {v}" for k, v in sorted(o["failures_by_code"].items())) + ".",
        ]
    cost = report.cost
    stand_in = all(m.startswith(("fake/", "ledger")) for m in report.models)
    if (cost["input_tokens"] or cost["output_tokens"]) and not stand_in:  # its tokens are not real
        per = (cost["input_tokens"] + cost["output_tokens"]) // max(1, cost["invoices"])
        tokens = (f"{cost['input_tokens']:,} input and {cost['output_tokens']:,} output tokens over "
                  f"{cost['invoices']} invoices (about {per:,} per invoice)")  # fmt: skip
        if cost["usd_total"]:
            text = (f"{tokens}: ${cost['usd_total']:.4f} in total, "
                    f"${(cost['usd_per_invoice'] or 0):.5f} per invoice (prices from `LLM_PRICE_TABLE`).")  # fmt: skip
        else:
            text = (f"{tokens}. No price is configured for "
                    f"{', '.join(f'`{m}`' for m in cost['unpriced_models']) or 'these models'}, so no cost "
                    "is shown; multiply by your model's price per token.")  # fmt: skip
        lines += ["", "## Cost", "", text]
    lines.append("")
    return "\n".join(lines)


def main(
    results: Annotated[list[Path] | None, typer.Option(help="Result files to combine (repeat)")] = None,
    out: Annotated[Path, typer.Option()] = HERE / "report.md",
    note: Annotated[list[str] | None, typer.Option(help="A line for the top (repeat)")] = None,
) -> None:
    files = results or [HERE / "results" / "latest.json"]
    runs = [json.loads(f.read_text()) for f in files]
    run: dict[str, Any] = {
        "config": runs[0]["config"]
        | {
            "split": " + ".join(r["config"]["split"] for r in runs),
            "wall_seconds": round(sum(r["config"]["wall_seconds"] for r in runs), 1),
        },
        "records": [rec for r in runs for rec in r["records"]],
    }
    prices = TypeAdapter(list[PriceEntry]).validate_json(os.environ.get("LLM_PRICE_TABLE", "[]"))
    report = compute(run, prices)
    images = charts(report, out.parent / "report-assets")
    out.write_text(render(report, images, note))
    typer.echo(f"Wrote {out} from {len(files)} run(s)")


if __name__ == "__main__":
    typer.run(main)
