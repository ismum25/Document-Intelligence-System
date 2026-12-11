"""Run the labelled set through the real API: `python -m eval.run_eval --split all`.

Signs in (EVAL_EMAIL / EVAL_PASSWORD), uploads batch by batch through Caddy (originals finish
before their duplicates are sent), waits on each batch's SSE stream, then collects every
document's status, timings and results. Writes eval/results/latest.json for metrics/report.

The LLM provider is the stack's configuration; `make eval PROVIDER=...` restarts the worker
with it, and FORCE_OUTAGE=1 opens Gemini's circuit first. `--provider` only labels the run.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

from eval.labels import FileLabel, Manifest

HERE = Path(__file__).parent
CHUNK = 20  # files per upload request (the API takes up to 50; smaller keeps memory flat)
BATCH_TIMEOUT_S = 1800


def _client(base_url: str) -> httpx.Client:
    # The dev stack uses Caddy's local CA; point EVAL_CA at its root certificate to verify it.
    verify: bool | str = os.environ.get("EVAL_CA") or False
    return httpx.Client(base_url=base_url, verify=verify, timeout=120,
                        headers={"Origin": base_url})  # fmt: skip


def sign_in(client: httpx.Client) -> str:
    email, password = os.environ.get("EVAL_EMAIL"), os.environ.get("EVAL_PASSWORD")
    if not email or not password:
        raise typer.BadParameter("set EVAL_EMAIL and EVAL_PASSWORD (a user made with make create-admin)")
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    r.raise_for_status()
    return str(r.json()["csrf_token"])


def upload(client: httpx.Client, csrf: str, root: Path, files: list[FileLabel], key: str) -> dict[str, Any]:
    """One multipart request; waits out 429/503 using Retry-After."""
    while True:
        handles = [(root / f.file).open("rb") for f in files]
        try:
            r = client.post(
                "/api/v1/documents",
                files=[("files", (f.file, h, "application/octet-stream")) for f, h in zip(files, handles, strict=True)],
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": key},
            )
        finally:
            for h in handles:
                h.close()
        if r.status_code in (429, 503):
            wait = int(r.headers.get("Retry-After", "10"))
            typer.echo(f"  {r.status_code}: waiting {wait}s")
            time.sleep(wait)
            continue
        r.raise_for_status()
        result: dict[str, Any] = r.json()
        return result


def wait_for_batch(client: httpx.Client, batch_id: str) -> None:
    """Follow the batch's SSE stream until its `end` event (every document terminal)."""
    deadline = time.monotonic() + BATCH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with client.stream("GET", f"/api/v1/batches/{batch_id}/events", timeout=None) as stream:
                if stream.status_code == 429:
                    time.sleep(5)
                    continue
                for line in stream.iter_lines():
                    if line.startswith("event: end"):
                        return
        except httpx.HTTPError:
            time.sleep(2)  # dropped stream: reconnect; the snapshot resumes it
    raise TimeoutError(f"batch {batch_id} didn't finish in {BATCH_TIMEOUT_S}s")


def _git_sha() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,  # noqa: S607
                             text=True, check=True, cwd=HERE)  # fmt: skip
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main(
    split: Annotated[str, typer.Option(help="heldout | tuning | real | all")] = "all",
    provider: Annotated[str, typer.Option(help="Label for the run (gemini|openrouter|auto|fake)")] = "auto",
    force_outage: Annotated[bool, typer.Option(help="Label: Gemini's circuit was forced open")] = False,
    dataset: Annotated[Path | None, typer.Option(help="Default: synthetic, or real-public for --split real")] = None,
    base_url: Annotated[str, typer.Option()] = os.environ.get("EVAL_BASE_URL", "https://localhost"),
    limit: Annotated[int | None, typer.Option(help="Only the first N files (seeding)")] = None,
    out: Annotated[Path, typer.Option()] = HERE / "results" / "latest.json",
) -> None:
    # Private real invoices go in eval/dataset/real (git-ignored): pass --dataset for them.
    root = dataset or HERE / "dataset" / ("real-public" if split == "real" else "synthetic")
    manifest = Manifest.model_validate_json((root / "manifest.json").read_text())
    files = [f for f in manifest.files if split in ("all", f.split) or split == "real"]
    files = files[:limit] if limit else files
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    started = time.time()
    records: list[dict[str, Any]] = []
    with _client(base_url) as client:
        csrf = sign_in(client)
        for batch_no in sorted({f.batch for f in files}):
            group = [f for f in files if f.batch == batch_no]
            typer.echo(f"batch {batch_no}: {len(group)} files")
            uploaded: list[tuple[FileLabel, dict[str, Any], str]] = []
            for i in range(0, len(group), CHUNK):
                part = group[i : i + CHUNK]
                body = upload(client, csrf, root, part, f"eval-{run_id}-{batch_no}-{i}")
                uploaded += [(f, d, body["batch_id"]) for f, d in zip(part, body["documents"], strict=True)]
            for batch_id in dict.fromkeys(b for _, _, b in uploaded):
                wait_for_batch(client, batch_id)
            for label, doc, _ in uploaded:
                detail = client.get(f"/api/v1/documents/{doc['id']}").json()
                results = None
                if detail["status"] in ("completed", "needs_review"):
                    results = client.get(f"/api/v1/documents/{doc['id']}/results").json()
                history = client.get(f"/api/v1/documents/{doc['id']}/history").json()
                records.append({"label": label.model_dump(), "document": detail, "results": results,
                                "jobs": history.get("jobs", [])})  # fmt: skip
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "config": {
            "run_id": run_id, "split": split, "provider_label": provider,
            "force_outage": force_outage, "base_url": base_url, "dataset_seed": manifest.seed,
            "git_sha": _git_sha(), "wall_seconds": round(time.time() - started, 1),
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
        },
        "records": records,
    }, indent=1))  # fmt: skip
    typer.echo(f"Wrote {len(records)} results to {out}")


if __name__ == "__main__":
    typer.run(main)
