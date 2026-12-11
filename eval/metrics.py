"""Eval metrics from a run (eval/results/*.json). Pure functions over the recorded results.

Field accuracy compares normalised values (Decimal, ISO date, ISO currency, alphanumeric
invoice number); names match when their normalised fuzzy ratio is at least 92. A null truth is
right only when the extraction is null too (abstention); anything else there is a hallucination.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import numpy as np
from app.ai.normalize import normalize_invoice_number, normalize_supplier
from app.core.config import PriceEntry
from rapidfuzz import fuzz
from scipy.optimize import linear_sum_assignment

from eval.labels import FIELDS

NAME_FIELDS = ("supplier_name", "customer_name")
AMOUNT_FIELDS = ("subtotal", "tax", "total")
FAULT_RULES = ("TOTAL_MISMATCH", "DUPLICATE_INVOICE", "DUPLICATE_FILE", "POSSIBLE_DUPLICATE",
               "RECON_AMOUNT_MISMATCH")  # fmt: skip


def _dec(value: Any) -> Decimal | None:
    try:
        return None if value in (None, "") else Decimal(str(value))
    except InvalidOperation:
        return None


def field_correct(name: str, truth: Any, got: Any) -> bool:
    if truth is None or got is None:
        return truth is None and got is None
    if name in AMOUNT_FIELDS:
        return _dec(truth) == _dec(got)
    if name == "invoice_number":
        return normalize_invoice_number(truth) == normalize_invoice_number(got)
    if name in NAME_FIELDS:
        return fuzz.ratio(normalize_supplier(truth), normalize_supplier(got)) >= 92
    return str(truth).strip().upper() == str(got).strip().upper()


def line_item_f1(truth: list[dict[str, Any]], got: list[dict[str, Any]]) -> tuple[int, int, int]:
    """(true positives, false positives, false negatives) after Hungarian matching on
    description similarity, counting a pair only when the amounts are equal too."""
    if not truth or not got:
        return 0, len(got), len(truth)
    score = np.zeros((len(truth), len(got)))
    for i, t in enumerate(truth):
        for j, g in enumerate(got):
            same_amount = _dec(t.get("amount")) == _dec(g.get("amount"))
            score[i, j] = fuzz.ratio(str(t.get("description") or ""), str(g.get("description") or "")) * same_amount
    rows, cols = linear_sum_assignment(-score)
    tp = sum(1 for r, c in zip(rows, cols, strict=True) if score[r, c] >= 80)
    return tp, len(got) - tp, len(truth) - tp


def _pct(values: list[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if values else None


def _task_seconds(jobs: list[dict[str, Any]]) -> float | None:
    """Time the workers actually spent on the document (sum of its task runs), without the
    time it waited in the queue behind other documents."""
    spans = [
        (datetime.fromisoformat(j["finished_at"]) - datetime.fromisoformat(j["started_at"])).total_seconds()
        for j in jobs
        if j.get("finished_at")
    ]
    return sum(spans) if spans else None


def _seconds(doc: dict[str, Any]) -> float | None:
    if not doc.get("completed_at"):
        return None
    start = datetime.fromisoformat(doc["created_at"])
    return (datetime.fromisoformat(doc["completed_at"]) - start).total_seconds()


@dataclass
class Report:
    config: dict[str, Any]
    by_split: dict[str, dict[str, Any]] = field(default_factory=dict)
    rules: dict[str, dict[str, float | int]] = field(default_factory=dict)
    timing: dict[str, dict[str, float | int | None]] = field(default_factory=dict)
    outcomes: dict[str, Any] = field(default_factory=dict)
    cost: dict[str, Any] = field(default_factory=dict)
    models: Counter[str] = field(default_factory=Counter)
    prompts: Counter[str] = field(default_factory=Counter)


def _match(label_inv: dict[str, Any], invoices: list[dict[str, Any]]) -> dict[str, Any] | None:
    if label_inv.get("sheet_row") is not None:
        return next((i for i in invoices if i.get("sheet_row") == label_inv["sheet_row"]), None)
    return next((i for i in invoices if i.get("page_start") == label_inv["page_start"]
                 and i.get("page_end") == label_inv["page_end"]), None)  # fmt: skip


def compute(run: dict[str, Any], prices: list[PriceEntry] | None = None) -> Report:
    report = Report(config=run["config"])
    acc: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    exact: dict[str, list[bool]] = defaultdict(list)
    segments: dict[str, list[bool]] = defaultdict(list)
    lines: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    null_truth: dict[str, list[bool]] = defaultdict(list)
    auto: dict[str, list[bool]] = defaultdict(list)
    rule_counts: dict[str, Counter[str]] = defaultdict(Counter)
    per_page: dict[str, list[float]] = defaultdict(list)
    latency_per_page: dict[str, list[float]] = defaultdict(list)
    per_doc: list[float] = []
    statuses: Counter[str] = Counter()
    ordinary: Counter[str] = Counter()  # statuses of files not built to fail
    failures: Counter[str] = Counter()
    expected_failures = [0, 0]
    tokens_in = tokens_out = 0
    micro_usd = Decimal(0)
    invoices_seen = 0
    unpriced: set[str] = set()
    first_start, last_end = None, None

    for rec in run["records"]:
        label, doc, results = rec["label"], rec["document"], rec["results"]
        split = label["split"]
        statuses[doc["status"]] += 1
        if doc["status"] == "failed":
            failures[doc.get("error_code") or "UNKNOWN"] += 1
        if label.get("expect_error_code"):
            expected_failures[1] += 1
            expected_failures[0] += doc.get("error_code") == label["expect_error_code"]
            continue
        ordinary[doc["status"]] += 1
        seconds = _seconds(doc)
        task = _task_seconds(rec.get("jobs", []))
        if seconds is not None and doc.get("page_count"):
            latency_per_page[label["variant"]].append(seconds / doc["page_count"])
            if task is not None:
                per_page[label["variant"]].append(task / doc["page_count"])
            per_doc.append(seconds)
            start, end = (
                datetime.fromisoformat(doc["created_at"]),
                datetime.fromisoformat(doc["completed_at"]),
            )
            first_start = min(first_start or start, start)
            last_end = max(last_end or end, end)
        got = (results or {}).get("invoices", [])
        raised = {i["rule_code"] for inv in got for i in inv.get("issues", [])}
        for inv in got:
            invoices_seen += 1
            tokens_in += inv.get("input_tokens") or 0
            tokens_out += inv.get("output_tokens") or 0
            model = "ledger rows (rules)" if inv.get("provider") == "rules" else f"{inv.get('provider')}/{inv.get('model')}"
            report.models[model] += 1
            if inv.get("prompt_version"):
                report.prompts[f"{inv['prompt_version']} {str(inv.get('prompt_hash'))[:12]}"] += 1
            if prices and inv.get("model") and (inv.get("input_tokens") or inv.get("output_tokens")):
                day = date.fromisoformat(doc["created_at"][:10])
                entries = [p for p in prices if p.model == inv["model"] and p.effective_from <= day]
                if entries:
                    p = max(entries, key=lambda e: e.effective_from)
                    micro_usd += (inv.get("input_tokens") or 0) * p.input_per_m
                    micro_usd += (inv.get("output_tokens") or 0) * p.output_per_m
                else:
                    unpriced.add(inv["model"])
        for code in FAULT_RULES:
            expected, seen = code in label["expected_issues"], code in raised
            rule_counts[code]["tp" if expected and seen else "fn" if expected else "fp" if seen else "tn"] += 1
        if label["variant"] == "ledger":
            continue  # ledger rows are inputs to reconciliation, scored by their own invoices below
        for truth in label["invoices"]:
            inv = _match(truth, got)
            segments[split].append(inv is not None)
            ok_all = True
            for name in FIELDS:
                value = inv.get(name) if inv else None
                accepted = [truth[name], *truth.get("aliases", {}).get(name, [])]
                ok = inv is not None and any(field_correct(name, t, value) for t in accepted)
                acc[split][name].append(ok)
                ok_all &= ok
                if inv is not None and all(t is None for t in accepted):
                    null_truth[split].append(inv is not None and value is None)
            t, f_p, f_n = line_item_f1(truth.get("line_items", []), (inv or {}).get("line_items", []))
            lines[split][0] += t
            lines[split][1] += f_p
            lines[split][2] += f_n
            exact[split].append(ok_all)
            if inv and inv.get("review_status") == "auto_approved":
                auto[split].append(ok_all)

    for split in sorted(acc):
        fields = {name: sum(v) / len(v) for name, v in acc[split].items() if v}
        tp, fp, fn = lines[split]
        report.by_split[split] = {
            "invoices": len(exact[split]),
            "field_accuracy": fields,
            "overall_field_accuracy": statistics.fmean(fields.values()) if fields else None,
            "document_exact_match": statistics.fmean(exact[split]) if exact[split] else None,
            "segmentation_accuracy": statistics.fmean(segments[split]) if segments[split] else None,
            "line_item_f1": (2 * tp / (2 * tp + fp + fn)) if tp + fp + fn else None,
            "abstention_accuracy": statistics.fmean(null_truth[split]) if null_truth[split] else None,
            "hallucination_rate": 1 - statistics.fmean(null_truth[split]) if null_truth[split] else None,
            "auto_approved": len(auto[split]),
            "auto_approve_precision": statistics.fmean(auto[split]) if auto[split] else None,
        }
    for code, c in rule_counts.items():
        report.rules[code] = {
            "tp": c["tp"], "fp": c["fp"], "fn": c["fn"],
            "precision": c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else float("nan"),
            "recall": c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else float("nan"),
        }  # fmt: skip
    for variant, values in sorted(latency_per_page.items()):
        work = per_page.get(variant, [])
        report.timing[variant] = {
            "documents": len(values),
            "p50_s_per_page": _pct(work, 50),
            "p95_s_per_page": _pct(work, 95),
            "p50_latency_s_per_page": _pct(values, 50),
        }
    total_pages = sum(r["document"].get("page_count") or 0 for r in run["records"]
                      if r["document"]["status"] != "failed")  # fmt: skip
    span = (last_end - first_start).total_seconds() if first_start and last_end else None
    report.outcomes = {
        "documents": sum(statuses.values()),
        "statuses": dict(statuses),
        "failures_by_code": dict(failures),
        "expected_failures_correct": expected_failures,
        "success_rate": (ordinary["completed"] + ordinary["needs_review"]) / max(1, sum(ordinary.values())),
        "doc_p50_s": _pct(per_doc, 50),
        "doc_p95_s": _pct(per_doc, 95),
        "pages_per_minute": total_pages / span * 60 if span else None,
    }  # fmt: skip
    report.cost = {
        "invoices": invoices_seen,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "usd_total": float(micro_usd / 10**6),
        "usd_per_invoice": float(micro_usd / 10**6 / invoices_seen) if invoices_seen else None,
        "unpriced_models": sorted(unpriced),
    }
    return report
