"""Real Recorded Audio Benchmark Runner for Sarvam Saaras v4 (codemix).

Evaluates real recorded warehouse utterances (.wav / .webm) from multiple speakers
against ground-truth transcripts and expected extracted business entities.
Computes:
- Word Error Rate (WER)
- Tamil Character Error Rate (CER)
- Exact Quantity, Damage, Correction/Negation, and Intent accuracies
- Median (p50) and 95th-percentile (p95) response latency

Usage:
  SARVAM_API_KEY=... python benchmarks/run_audio_benchmark.py --manifest benchmarks/manifest.jsonl --lang unknown
"""
import argparse
import json
import os
import statistics
import sys
from pathlib import Path
from typing import List, Dict, Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.asr_service import transcribe_audio_sarvam, is_sarvam_configured
from backend.voice_parser import extract_spoken_quantities


def _levenshtein(seq1: List[str], seq2: List[str]) -> int:
    m, n = len(seq1), len(seq2)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, n + 1):
            temp = dp[j]
            cost = 0 if seq1[i - 1] == seq2[j - 1] else 1
            dp[j] = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev = temp
    return dp[n]


def word_error_rate(ref: str, hyp: str) -> float:
    r_words = ref.lower().split()
    h_words = hyp.lower().split()
    if not r_words:
        return 0.0 if not h_words else 1.0
    return _levenshtein(r_words, h_words) / len(r_words)


def tamil_char_error_rate(ref: str, hyp: str) -> float:
    r_chars = [c for c in ref if "\u0B80" <= c <= "\u0BFF"]
    h_chars = [c for c in hyp if "\u0B80" <= c <= "\u0BFF"]
    if not r_chars:
        return 0.0
    return _levenshtein(r_chars, h_chars) / len(r_chars)


def run_benchmark(manifest_path: Path, language_code: str) -> Dict[str, Any]:
    if not is_sarvam_configured():
        raise RuntimeError("SARVAM_API_KEY must be set in environment to run real audio benchmark.")

    rows = [json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    latencies: List[float] = []
    wers: List[float] = []
    cers: List[float] = []
    qty_ok = qty_total = 0
    dmg_ok = dmg_total = 0
    corr_ok = corr_total = 0
    intent_ok = 0

    for idx, row in enumerate(rows, 1):
        audio_file = Path(row["audio_path"])
        audio_bytes = audio_file.read_bytes()
        asr_res = transcribe_audio_sarvam(
            audio_bytes=audio_bytes,
            filename=audio_file.name,
            content_type="audio/wav" if audio_file.suffix == ".wav" else "audio/webm",
            language_code=language_code,
        )
        latencies.append(asr_res.latency_ms)
        gt = row["ground_truth"]
        wers.append(word_error_rate(gt, asr_res.transcript))
        if any("\u0B80" <= c <= "\u0BFF" for c in gt):
            cers.append(tamil_char_error_rate(gt, asr_res.transcript))

        parsed = extract_spoken_quantities(asr_res.transcript)
        exp = row.get("expected", {})
        if "received_qty" in exp:
            qty_total += 1
            if parsed.get("received_qty") == exp["received_qty"]:
                qty_ok += 1
        if "damaged_qty" in exp:
            dmg_total += 1
            if parsed.get("damaged_qty") == exp["damaged_qty"]:
                dmg_ok += 1
        if exp.get("is_correction") or exp.get("is_negative"):
            corr_total += 1
            if parsed.get("is_correction") == exp.get("is_correction", parsed.get("is_correction")):
                corr_ok += 1
        if "intent" in exp and parsed.get("intent") == exp["intent"]:
            intent_ok += 1

        print(f"[{idx}/{len(rows)}] GT={gt!r} | ASR={asr_res.transcript!r} | {asr_res.latency_ms:.0f}ms")

    lat_sorted = sorted(latencies)
    p50 = statistics.median(lat_sorted) if lat_sorted else 0.0
    p95 = lat_sorted[min(len(lat_sorted) - 1, int(0.95 * len(lat_sorted)))] if lat_sorted else 0.0

    summary = {
        "total_recordings": len(rows),
        "language_code": language_code,
        "avg_wer": round(sum(wers) / len(wers), 4) if wers else None,
        "avg_tamil_cer": round(sum(cers) / len(cers), 4) if cers else None,
        "quantity_accuracy": round(qty_ok / qty_total, 4) if qty_total else None,
        "damage_accuracy": round(dmg_ok / dmg_total, 4) if dmg_total else None,
        "correction_accuracy": round(corr_ok / corr_total, 4) if corr_total else None,
        "intent_accuracy": round(intent_ok / len(rows), 4) if rows else None,
        "p50_latency_ms": round(p50, 2),
        "p95_latency_ms": round(p95, 2),
    }
    print("\nBENCHMARK SUMMARY:", json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--lang", type=str, default="unknown")
    args = parser.parse_args()
    run_benchmark(args.manifest, args.lang)
