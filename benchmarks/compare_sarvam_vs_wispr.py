"""Repeatable Comparative Benchmark: Sarvam Saaras v4 vs. Wispr Flow API.

Runs identical audio recordings from a JSONL manifest through both providers
and measures:
- Transcription accuracy (1 - WER)
- Quantity extraction accuracy (received, damaged, missing, invoiced, PO)
- Supplier & PO identification accuracy
- Correction / negation accuracy
- End-to-end latency (mean, p50, p95)
- API failure count
- Published cost per audio minute (Sarvam: INR 0.49/min; Wispr: partner-gated)

Usage:
  python benchmarks/compare_sarvam_vs_wispr.py --manifest benchmarks/manifest.jsonl
"""
import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.asr_service import is_sarvam_configured, transcribe_audio_sarvam
from backend.voice_parser import extract_spoken_quantities
from backend.wispr_asr_service import is_wispr_configured, transcribe_audio_wispr


def _wer(ref: str, hyp: str) -> float:
    r = ref.strip().lower().split()
    h = hyp.strip().lower().split()
    if not r:
        return 0.0 if not h else 1.0
    dp = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, len(h) + 1):
            cur = dp[j]
            cost = 0 if r[i - 1] == h[j - 1] else 1
            dp[j] = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev = cur
    return dp[len(h)] / len(r)


def _evaluate_provider(
    name: str,
    rows: List[Dict[str, Any]],
    transcribe_fn,
    keyterms: str = "Sri Murugan Traders, PO-DEMO-1, Ponni Rice, Toor Dal, bag, kg, damage, missing",
) -> Dict[str, Any]:
    latencies: List[float] = []
    wers: List[float] = []
    qty_ok = 0
    qty_total = 0
    corr_ok = 0
    corr_total = 0
    sup_po_ok = 0
    sup_po_total = 0
    failures = 0

    for row in rows:
        audio_path = Path(row["audio_path"])
        if not audio_path.exists():
            failures += 1
            continue

        audio_bytes = audio_path.read_bytes()
        ctype = "audio/wav" if audio_path.suffix.lower() == ".wav" else "audio/webm"
        res = transcribe_fn(
            audio_bytes=audio_bytes,
            filename=audio_path.name,
            content_type=ctype,
            keyterms=keyterms,
            language_code=row.get("language_hint"),
        )
        if res.error:
            failures += 1
            continue

        latencies.append(res.latency_ms)
        gt = row.get("ground_truth", "")
        if gt:
            wers.append(_wer(gt, res.transcript))

        exp = row.get("expected") or {}
        parsed = extract_spoken_quantities(res.transcript)

        for field in ("received_qty", "damaged_qty", "missing_qty", "invoiced_qty", "po_qty"):
            if field in exp:
                qty_total += 1
                if parsed.get(field) == exp[field]:
                    qty_ok += 1

        if "is_correction" in exp or "is_negative" in exp:
            corr_total += 1
            if (
                parsed.get("is_correction") == exp.get("is_correction", parsed.get("is_correction"))
                and parsed.get("is_negative") == exp.get("is_negative", parsed.get("is_negative"))
            ):
                corr_ok += 1

        if "supplier_or_po" in exp:
            sup_po_total += 1
            if exp["supplier_or_po"].lower() in res.transcript.lower():
                sup_po_ok += 1

    sorted_lat = sorted(latencies)
    p50 = statistics.median(sorted_lat) if sorted_lat else 0.0
    p95 = sorted_lat[min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))] if sorted_lat else 0.0
    mean_wer = statistics.mean(wers) if wers else 1.0

    return {
        "provider": name,
        "samples": len(rows),
        "api_failures": failures,
        "transcription_accuracy": round(max(0.0, 1.0 - mean_wer), 4),
        "qty_accuracy": round(qty_ok / qty_total, 4) if qty_total else None,
        "correction_negation_accuracy": round(corr_ok / corr_total, 4) if corr_total else None,
        "supplier_po_accuracy": round(sup_po_ok / sup_po_total, 4) if sup_po_total else None,
        "latency_mean_ms": round(statistics.mean(latencies), 2) if latencies else 0.0,
        "latency_p50_ms": round(p50, 2),
        "latency_p95_ms": round(p95, 2),
        "cost_per_audio_min": "INR 0.49 (excl. GST)" if name == "sarvam" else "N/A (partner-gated pricing)",
    }


def main():
    parser = argparse.ArgumentParser(description="Compare Sarvam Saaras v4 vs. Wispr Flow API")
    parser.add_argument("--manifest", required=True, help="Path to JSONL benchmark manifest")
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print(json.dumps({"error": f"Manifest not found: {manifest_path}"}))
        sys.exit(1)

    rows = [json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    report: Dict[str, Any] = {
        "manifest": str(manifest_path),
        "total_samples": len(rows),
        "sarvam_configured": is_sarvam_configured(),
        "wispr_configured": is_wispr_configured(),
        "results": [],
    }

    if is_sarvam_configured():
        report["results"].append(_evaluate_provider("sarvam", rows, transcribe_audio_sarvam))
    if is_wispr_configured():
        report["results"].append(_evaluate_provider("wispr", rows, transcribe_audio_wispr))

    if not report["results"]:
        report["note"] = "No ASR API keys configured; set SARVAM_API_KEY and/or WISPR_API_KEY to run live audio comparison."

    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
