"""Record the captioned walkthrough: the brief's tasks 1-7 on a running stack (Playwright video).

    frontend/tests/walkthrough/record.sh        # fresh empty stack, record, clean up (preferred)
    E2E_EMAIL=... E2E_PASSWORD=... python frontend/tests/walkthrough/record_walkthrough.py

Run it against an empty database so only this demo appears. Needs Python Playwright with
Chromium, the labelled set (`make dataset COUNT=40 SEED=9`), optionally `markdown` (renders
eval/report.md) and ffmpeg or `imageio-ffmpeg` (fast-forwards the processing waits and
compresses). Writes docs/walkthrough/walkthrough.mp4 and preview.gif (the README's autoplaying preview). Captions are drawn into the page by the
recorder; the app is unchanged and every result shown is real processing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

BASE = os.environ.get("BASE_URL", "https://localhost")
ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "backend" / "tests" / "fixtures"
SYNTHETIC = ROOT / "eval" / "dataset" / "synthetic"
RECEIPT = ROOT / "eval" / "dataset" / "real-public" / "pdfs" / "invoice-08.pdf"
OUT = Path(os.environ.get("WALKTHROUGH_OUT", ROOT / "docs" / "walkthrough"))
SIZE = {"width": 1280, "height": 800}
WAIT_MS = 1_200_000  # a free-tier key is paced; give processing up to 20 minutes

CAPTION_JS = """text => {
  let el = document.getElementById('wt-caption');
  if (!el) {
    el = document.createElement('div');
    el.id = 'wt-caption';
    Object.assign(el.style, {position: 'fixed', left: '50%', bottom: '24px',
      transform: 'translateX(-50%)', maxWidth: '920px', padding: '12px 20px',
      background: 'rgba(29,36,48,0.94)', color: '#fff', borderRadius: '6px', zIndex: 99999,
      font: '600 17px/1.4 system-ui, sans-serif', boxShadow: '0 4px 18px rgba(0,0,0,0.25)',
      pointerEvents: 'none', textAlign: 'center'});
    document.body.appendChild(el);
  }
  el.textContent = text;
}"""

PRETTY_JSON_JS = """() => {
  const data = JSON.parse(document.body.innerText);
  const pre = document.createElement('pre');
  pre.textContent = JSON.stringify(data, null, 2);
  Object.assign(pre.style, {font: '13px/1.45 ui-monospace, monospace', margin: '24px 32px 120px',
    whiteSpace: 'pre-wrap'});
  document.body.replaceChildren(pre);
}"""


def demo_files() -> tuple[list[Path], list[Path], dict[str, str]]:
    """Pick the demo files by role from the labelled set's manifest."""
    manifest = json.loads((SYNTHETIC / "manifest.json").read_text())["files"]

    def first(pred: object) -> dict:  # type: ignore[type-arg]
        return next(f for f in manifest if pred(f))  # type: ignore[operator]

    number = {f["file"]: (f["invoices"] or [{}])[0].get("invoice_number") for f in manifest}
    by_number = {n: f["file"] for f in manifest if f["batch"] == 0 for n in [number[f["file"]]]}
    exact = first(lambda f: "DUPLICATE_INVOICE" in f["expected_issues"] and f["file"].endswith(".pdf"))
    near = first(lambda f: "POSSIBLE_DUPLICATE" in f["expected_issues"])
    near_original = by_number[number[near["file"]].removesuffix("B")]
    jpg = first(lambda f: f["variant"] == "photo" and f["file"].endswith(".jpg")
                and "TOTAL_MISMATCH" in f["expected_issues"])  # fmt: skip
    tiff = first(lambda f: f["variant"] == "photo" and f["file"].endswith(".tiff"))
    multi = first(lambda f: f["variant"] == "multi")
    ledger_batch = first(lambda f: f["variant"] == "ledger")["batch"]
    month_end = [f["file"] for f in manifest if f["batch"] == ledger_batch]
    ledgers = [f["file"] for f in manifest
               if f["variant"] == "ledger" and f["batch"] != ledger_batch]  # fmt: skip
    mismatch = first(lambda f: "RECON_AMOUNT_MISMATCH" in f["expected_issues"]
                     and f["batch"] == ledger_batch)  # fmt: skip
    mixed = [SYNTHETIC / n for n in (near_original, near["file"], by_number[number[exact["file"]]],
                                     exact["file"], multi["file"], jpg["file"], tiff["file"])]
    mixed += [FIXTURES / "invoice.png", RECEIPT, FIXTURES / "corrupt.pdf"]
    month = [SYNTHETIC / n for n in month_end + ledgers] + [FIXTURES / "workbook.xlsx"]
    names = {"near": near["file"], "exact": exact["file"], "multi": multi["file"],
             "jpg": jpg["file"], "mismatch": mismatch["file"],
             "mismatch_number": number[mismatch["file"]]}  # fmt: skip
    return mixed, month, names


def test_counts() -> str:
    results = ROOT / "docs" / "test-results"

    def grab(name: str, pattern: str) -> str:
        found = re.search(pattern, (results / name).read_text()) if (results / name).exists() else None
        return found.group(1) if found else "?"

    return (f"{grab('backend-summary.txt', r'(\d+) passed')} backend "
            f"({grab('backend-summary.txt', r'TOTAL\s+\d+\s+\d+\s+(\d+%)')} coverage), "
            f"{grab('frontend-summary.txt', r'Tests\s+(\d+) passed')} frontend and "
            f"{grab('e2e-junit.xml', r'tests=\"(\d+)\"')} end-to-end tests pass")  # fmt: skip


def report_page(folder: Path) -> Path:
    """eval/report.md as a page, with the test totals on top."""
    text = (ROOT / "eval" / "report.md").read_text()
    text = text.replace("](report-assets/", f"]({(ROOT / 'eval' / 'report-assets').as_uri()}/")
    try:
        import markdown

        body = markdown.markdown(text, extensions=["tables"])
    except ImportError:
        body = f"<pre>{text}</pre>"
    page = folder / "report.html"
    page.write_text(
        "<!doctype html><meta charset=utf-8><style>body{font:15px/1.5 system-ui,sans-serif;"
        "max-width:980px;margin:32px auto 160px;color:#1d2430}table{border-collapse:collapse;"
        "margin:12px 0}td,th{border:1px solid #d5d9df;padding:4px 10px;text-align:left}"
        "img{max-width:640px}blockquote{margin:12px 0;padding:8px 14px;background:#f3f4f6}"
        ".tests{padding:12px 16px;background:#e8f3ec;border-radius:6px;font-weight:600}</style>"
        f"<p class=tests>Automated tests (docs/test-results/): {test_counts()}.</p>{body}"
    )
    return page


def main() -> None:
    email, password = os.environ["E2E_EMAIL"], os.environ["E2E_PASSWORD"]
    mixed, month, names = demo_files()
    OUT.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="walkthrough-"))
    fast: list[tuple[float, float]] = []  # waits to fast-forward, in seconds of video

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, slow_mo=90)
        ctx = browser.new_context(ignore_https_errors=True, viewport=SIZE,
                                  record_video_dir=str(staging), record_video_size=SIZE)  # fmt: skip
        page = ctx.new_page()
        t0 = time.monotonic()

        def caption(text: str, hold: float = 3.0) -> None:
            page.evaluate(CAPTION_JS, text)
            time.sleep(hold)

        def wait_fast(names_: list[str], failed: tuple[str, ...] = ()) -> None:
            caption("Processing in the background… (fast-forward)", 0)
            start = time.monotonic() - t0
            for name in names_:
                row = page.get_by_role("row", name=re.compile(re.escape(name)))
                if name in failed:
                    row.get_by_text("Failed").wait_for(timeout=WAIT_MS)
                else:
                    row.get_by_role("link", name=re.compile("Review|Open")).wait_for(timeout=WAIT_MS)
            fast.append((start, time.monotonic() - t0))

        def open_document(name: str) -> None:
            page.get_by_role("link", name="Documents", exact=True).click()
            page.get_by_role("heading", name="Documents").wait_for()
            page.get_by_role("link", name=name, exact=True).click()
            page.get_by_role("region", name="Extracted fields").wait_for()
            page.wait_for_load_state("networkidle")

        def show_issues(text: str, hold: float = 4.5) -> None:
            issues = page.get_by_role("region", name="Issues")
            issues.evaluate("el => el.scrollIntoView({block: 'center'})")  # clear of the caption
            caption(text, hold)

        # Sign in
        page.goto(f"{BASE}/inbox")
        page.wait_for_load_state("networkidle")
        caption("DocIntel: the AI Engineer brief, task by task, on a live stack. "
                "Real OCR, a real vision LLM, Postgres + pgvector, Redis workers.", 3)  # fmt: skip
        caption("The sign-in page shows the idea: every value traced to where it is printed, "
                "and the sums checked by the server.", 3.5)  # fmt: skip
        page.get_by_role("button", name=re.compile("Tax")).hover()
        time.sleep(1.5)
        page.get_by_label("Email").fill(email)
        page.get_by_label("Password").fill(password)
        page.get_by_role("button", name="Sign in").click()
        page.get_by_role("heading", name="Inbox").wait_for()
        caption("Accounts are created by an admin; there are no default users.", 2.5)

        # Task 1 + 6: one upload, every format
        caption("Task 1 · One upload, every format: digital, scanned and multi-invoice PDFs, "
                "JPG / PNG / TIFF photos, a real receipt photo, and a damaged PDF.", 4)  # fmt: skip
        page.locator('input[type="file"]').set_input_files([str(f) for f in mixed])
        caption("Task 4 · The upload returns at once; OCR and AI run in background workers. "
                "Progress streams live (SSE), page by page.", 6)  # fmt: skip
        wait_fast([f.name for f in mixed], failed=("corrupt.pdf",))
        caption("Task 1 · The damaged PDF fails with a plain reason; the rest of the batch "
                "carries on.", 4)  # fmt: skip
        corrupt = page.get_by_role("row", name=re.compile("corrupt\\.pdf"))
        corrupt.get_by_role("button", name="Retry").click()
        caption("Task 4 · Retry calls the reprocess API: the failed job runs again. A damaged "
                "file fails again, with the same reason.", 3.5)  # fmt: skip
        corrupt.get_by_role("button", name="Retry").wait_for(timeout=120_000)

        # Task 1: a multi-invoice PDF is split
        open_document(names["multi"])
        tabs = page.get_by_role("navigation", name="Invoices in this document")
        caption("Task 1 · A multi-page PDF holding three invoices is split into three, each "
                "with its own fields and evidence.", 4)  # fmt: skip
        tabs.get_by_role("button").nth(1).click()
        page.wait_for_load_state("networkidle")
        caption("Each invoice in the file is reviewed on its own.", 2.5)

        # Task 2 + 6: a real receipt photo, evidence, correction, approval, JSON
        open_document(RECEIPT.name)
        caption("Task 2 · A real receipt photo (public dataset): OCR text and the page image go "
                "to the LLM; every value must quote where it is printed.", 4.5)  # fmt: skip
        page.get_by_role("button", name="Total", exact=False).last.click()
        caption("Clicking a value highlights its evidence on the page. Values that can't be "
                "found are left empty and flagged, never invented.", 4.5)  # fmt: skip
        caption("Task 3 · The tape checks the arithmetic on the server: lines (tax included) "
                "= total, subtotal + tax = total.", 4.5)  # fmt: skip
        page.get_by_role("button", name="Edit Customer").click()
        box = page.get_by_role("textbox", name="Customer")
        box.fill("Demo Customer, Lda.")
        caption("Task 6 · Correct a value inline. It is validated, saved with a version and "
                "audited (who, when, old and new value).", 3.5)  # fmt: skip
        box.press("Enter")
        page.get_by_text("Corrected by a reviewer").first.wait_for()
        page.get_by_role("button", name="Approve").click()
        page.locator(".status").filter(has_text="Approved").first.wait_for()
        caption("Approved. Keyboard: j/k move between fields, e edits, a approves.", 3)
        doc_id = page.url.rstrip("/").split("/")[-1]
        page.goto(f"{BASE}/api/v1/documents/{doc_id}/results")
        page.evaluate(PRETTY_JSON_JS)
        caption("Task 2 + 4 · The same result as structured JSON from the REST API "
                "(GET /api/v1/documents/{id}/results).", 4)  # fmt: skip
        page.mouse.wheel(0, 900)
        time.sleep(2.5)
        page.go_back()
        page.get_by_role("region", name="Extracted fields").wait_for()

        # Task 3: validation on a poor photo, then PDF <-> PDF
        open_document(names["jpg"])
        show_issues("Task 3 · A blurry phone photo whose printed total isn't subtotal + tax: the "
                    "tape shows the exact difference and the invoice waits for review.", 5)  # fmt: skip
        open_document(names["exact"])
        show_issues("Task 3 · PDF ↔ PDF: the same invoice arriving again is caught, by file "
                    "hash and by supplier + invoice number.")  # fmt: skip
        open_document(names["near"])
        show_issues("…and a re-issued copy of a scanned invoice, with a changed number, is "
                    "flagged as a possible duplicate (fuzzy match).")  # fmt: skip

        # Task 1 + 3: month-end, PDF <-> Excel
        page.get_by_role("link", name="Inbox", exact=True).click()
        page.get_by_role("heading", name="Inbox").wait_for()
        caption("Month-end check: an Excel ledger with the invoices it lists, plus a CSV and "
                "an XLS ledger and a two-sheet workbook.", 4)  # fmt: skip
        page.locator('input[type="file"]').set_input_files([str(f) for f in month])
        wait_fast([f.name for f in month])
        caption("Spreadsheets are parsed, not guessed: every ledger row becomes a record, "
                "across sheets.", 3)  # fmt: skip
        open_document(names["mismatch"])
        show_issues("Task 3 · PDF ↔ Excel: each invoice is matched to its ledger row. This "
                    "PDF's total differs from the ledger, so it is flagged.", 5.5)  # fmt: skip

        # Documents and Task 5: search
        page.get_by_role("link", name="Documents", exact=True).click()
        page.get_by_role("heading", name="Documents").wait_for()
        caption("Task 5 · Every document with its type, status and processing history; "
                "failures say what to do next.", 3.5)  # fmt: skip
        page.get_by_role("link", name="Search", exact=True).click()
        search = page.get_by_role("searchbox", name="Search invoices")
        page.get_by_role("radio", name="Similar meaning").check()
        search.fill("office furniture")
        page.wait_for_timeout(2500)
        caption("Task 5 · Similar meaning, with local embeddings in pgvector: 'office furniture' "
                "finds office chairs and a laptop stand without sharing a word.", 4.5)  # fmt: skip
        page.get_by_role("radio", name="Exact words").check()
        search.fill(names["mismatch_number"])
        page.get_by_label("Review").select_option("needs_review")
        page.get_by_label("Total from").fill("1000")
        page.wait_for_timeout(2500)
        caption("Exact words: the invoice number finds the PDF and its ledger row side by side. "
                "Filters: supplier, dates, amounts, currency, review status.", 4.5)  # fmt: skip

        # Task 7: tests and evaluation, then the overview
        page.goto(report_page(staging).as_uri())
        caption("Task 7 · Automated tests and an evaluation on a labelled set: accuracy, "
                "processing time, success and failure rates (eval/report.md).", 4)  # fmt: skip
        for _ in range(5):
            page.mouse.wheel(0, 650)
            time.sleep(1.6)
        page.goto(f"{BASE}/overview")
        page.get_by_role("heading", name="Overview").wait_for()
        page.wait_for_load_state("networkidle")
        caption("Overview: documents by status, throughput, the review backlog and why files "
                "failed.", 4)  # fmt: skip
        page.get_by_role("button", name="Sign out").click()
        page.get_by_label("Email").wait_for()
        caption("Signing out ends the session on the server. Setup, architecture and "
                "results: README.md.", 3)  # fmt: skip

        video = page.video
        ctx.close()
        browser.close()
        raw = Path(video.path()) if video else None
    if raw is None:
        raise SystemExit("no video was recorded")
    final = OUT / "walkthrough.mp4"
    finish(raw, final, fast)
    shutil.rmtree(staging)  # the recorder's own temporary folder
    print(f"Wrote {final} ({final.stat().st_size / 1e6:.1f} MB)")


def _ffmpeg() -> str | None:
    found = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except ImportError:
        return None


def finish(raw: Path, final: Path, fast: list[tuple[float, float]]) -> None:
    """Fast-forward the waits to about 12 s each and encode H.264 MP4, which plays everywhere
    (GitHub, Windows, macOS, iOS). Without ffmpeg the raw WebM is kept next to it instead."""
    ffmpeg = _ffmpeg()
    if ffmpeg is None:
        shutil.copy(raw, final.with_suffix(".webm"))
        return
    parts: list[tuple[float, float | None, float]] = []
    t = 0.0
    for start, end in fast:
        parts += [(t, start, 1.0), (start, end, max(1.0, (end - start) / 12))]
        t = end
    parts.append((t, None, 1.0))
    graph = ";".join(
        f"[0:v]trim=start={a:.2f}{f':end={b:.2f}' if b is not None else ''},"
        f"setpts=(PTS-STARTPTS)/{k:.3f}[v{i}]"
        for i, (a, b, k) in enumerate(parts)
    )
    graph += ";" + "".join(f"[v{i}]" for i in range(len(parts)))
    graph += f"concat=n={len(parts)}:v=1:a=0,fps=15[out]"
    subprocess.run(  # noqa: S603 - fixed arguments, our own files
        [ffmpeg, "-loglevel", "error", "-y", "-i", str(raw), "-filter_complex", graph,
         "-map", "[out]", "-c:v", "libx264", "-crf", "30", "-preset", "slow",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(final)],
        check=True,
    )  # fmt: skip
    # GitHub plays no video by itself; an animated GIF (3x speed, under 5 MB) does.
    palette = ("setpts=PTS/3,fps=6,scale=720:-1:flags=lanczos,split[a][b];"
               "[a]palettegen=max_colors=96:stats_mode=diff[p];"
               "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle")  # fmt: skip
    subprocess.run(  # noqa: S603 - fixed arguments, our own files
        [ffmpeg, "-loglevel", "error", "-y", "-i", str(final), "-vf", palette, "-loop", "0",
         str(final.with_name("preview.gif"))],
        check=True,
    )  # fmt: skip


if __name__ == "__main__":
    main()
