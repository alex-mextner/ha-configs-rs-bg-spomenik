#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Confirm coarse hits using native fire motion and full-band audio subwindows."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image, ImageDraw
from scipy.signal import butter, resample_poly, sosfilt

if TYPE_CHECKING:
    from types import ModuleType
    from typing import Any

SECONDS = 8
PADDING = 0.5
AUDIO_RATE = 16000
BLOCKS = 4
AUDIO_SUBSAMPLES = 8
AUDIO_BANDS = ((120, 1500), (1500, 7000))
COARSE_LIMIT = 16
ENERGY_FLOOR = 1e-12


def centered_cosine(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float]:
    """Compare changing signals after removing each window's constant offset."""
    x = a.astype(np.float64) - np.mean(a, axis=0)
    y = b.astype(np.float64) - np.mean(b, axis=0)
    ea, eb = float(np.sum(x * x)), float(np.sum(y * y))
    score = (
        float(np.sum(x * y) / np.sqrt(ea * eb)) if min(ea, eb) > ENERGY_FLOOR else 0.0
    )
    return score, ea, eb


def sustained_score(a: np.ndarray, b: np.ndarray, threshold: float) -> dict[str, Any]:
    """Require agreement in every one of four consecutive two-second blocks."""
    blocks = [
        centered_cosine(x, y)
        for x, y in zip(
            np.array_split(a, BLOCKS), np.array_split(b, BLOCKS), strict=True
        )
    ]
    scores = [value[0] for value in blocks]
    energies_a, energies_b = [v[1] for v in blocks], [v[2] for v in blocks]
    return {
        "confirmed": bool(min(scores) >= threshold),
        "full_window_correlation": centered_cosine(a, b)[0],
        "minimum_block_correlation": min(scores),
        "block_correlations": scores,
        "block_energy_fraction_a": [
            e / max(sum(energies_a), ENERGY_FLOOR) for e in energies_a
        ],
        "block_energy_fraction_b": [
            e / max(sum(energies_b), ENERGY_FLOOR) for e in energies_b
        ],
        "block_rms_a": [
            float(np.sqrt(e / max(a.size / BLOCKS, 1))) for e in energies_a
        ],
        "block_rms_b": [
            float(np.sqrt(e / max(b.size / BLOCKS, 1))) for e in energies_b
        ],
        "threshold": threshold,
        "samples": len(a),
        "subwindows": BLOCKS,
    }


def integer_alignment(
    a: np.ndarray, b: np.ndarray, rate: float, track: str
) -> dict[str, Any]:
    """Refine the coarse offset while demanding sustained block agreement."""
    width = round(SECONDS * rate) - (1 if track == "video_analysis" else 0)
    begin = round(PADDING * rate)
    radius = round((0.004 if track == "audio_analysis" else PADDING) * rate)
    window = a[begin : begin + width]
    threshold = 0.985 if track == "audio_analysis" else 0.96
    best = {"minimum_block_correlation": -2.0, "confirmed": False}
    for offset in range(-radius, radius + 1):
        start = begin + offset
        if start < 0 or start + width > len(b) or len(window) != width:
            continue
        score = sustained_score(window, b[start : start + width], threshold)
        if score["minimum_block_correlation"] > best["minimum_block_correlation"]:
            best = {**score, "offset_samples": offset, "offset_seconds": offset / rate}
    return best


def aligned_audio(samples: np.ndarray, rate: float, offset: float) -> np.ndarray:
    """Return the declared eight-second segment at one refined sample offset."""
    dense = resample_poly(samples, AUDIO_SUBSAMPLES, 1)
    begin = round((PADDING * rate + offset) * AUDIO_SUBSAMPLES)
    width = round(SECONDS * rate * AUDIO_SUBSAMPLES)
    return dense[begin : begin + width]


def fractional_audio(
    a: np.ndarray, b: np.ndarray, score: dict[str, Any], rate: float
) -> dict[str, Any]:
    """Resolve codec/resampling phase to one eighth of a decoded audio sample."""
    if "offset_samples" not in score:
        return score
    x = aligned_audio(a, rate, 0)
    dense = resample_poly(b, AUDIO_SUBSAMPLES, 1)
    center = round((PADDING * rate + score["offset_samples"]) * AUDIO_SUBSAMPLES)
    best = {"minimum_block_correlation": -2.0, "confirmed": False}
    for fraction in range(-AUDIO_SUBSAMPLES, AUDIO_SUBSAMPLES + 1):
        start = center + fraction
        y = dense[start : start + len(x)]
        if len(x) != len(y):
            continue
        refined = sustained_score(x, y, 0.985)
        if refined["minimum_block_correlation"] > best["minimum_block_correlation"]:
            offset = score["offset_samples"] + fraction / AUDIO_SUBSAMPLES
            best = {
                **refined,
                "offset_samples": offset,
                "offset_seconds": offset / rate,
            }
    return {
        **best,
        "fractional_sample_resolution": 1 / AUDIO_SUBSAMPLES,
        "decoded_sample_rate": rate,
        "interpolated_sample_rate": rate * AUDIO_SUBSAMPLES,
    }


def filtered_band(
    samples: np.ndarray, rate: float, band: tuple[int, int]
) -> np.ndarray:
    """Isolate an acoustic frequency band to exclude a shared low room tone."""
    sections = butter(4, band, btype="bandpass", fs=rate, output="sos")
    return sosfilt(sections, samples)


def audio_band_checks(
    a: np.ndarray, b: np.ndarray, score: dict[str, Any], rate: float
) -> dict[str, Any]:
    """Require sustained agreement in two separate crackle frequency bands."""
    checks = {}
    for band in AUDIO_BANDS:
        x = aligned_audio(filtered_band(a, rate, band), rate, 0)
        y = aligned_audio(
            filtered_band(b, rate, band), rate, score.get("offset_samples", 0)
        )
        count = min(len(x), len(y))
        checks[f"{band[0]}-{band[1]}Hz"] = sustained_score(x[:count], y[:count], 0.985)
    return checks


def best_alignment(
    a: np.ndarray, b: np.ndarray, rate: float, track: str
) -> dict[str, Any]:
    """Refine audio timing and require broadband evidence beyond a common hum."""
    score = integer_alignment(a, b, rate, track)
    if track != "audio_analysis":
        return score
    refined = fractional_audio(a, b, score, rate)
    bands = audio_band_checks(a, b, refined, rate)
    return {
        **refined,
        "integer_minimum_block_correlation": score["minimum_block_correlation"],
        "broadband_confirmed": refined["confirmed"],
        "frequency_bands": bands,
        "confirmed": refined["confirmed"]
        and all(v["confirmed"] for v in bands.values()),
    }


def signal_envelopes(signals: list[np.ndarray]) -> list[np.ndarray]:
    """Reduce each waveform to the same 1200 peak-amplitude bins."""
    return [
        np.array([np.max(np.abs(part)) for part in np.array_split(s, 1200)])
        for s in signals
    ]


def draw_signals(
    draw: ImageDraw.ImageDraw, signals: list[np.ndarray], baseline: int, amplitude: int
) -> None:
    """Draw paired signals with a common scale and fixed blue/orange colors."""
    peak = max(float(np.max(np.abs(s))) for s in signals)
    colors = [(68, 190, 255), (255, 160, 64)]
    for signal, color in zip(signals, colors, strict=True):
        positions = np.linspace(0, len(signal) - 1, 1200).astype(int)
        points = [
            (40 + i, baseline - amplitude * float(signal[j]) / max(peak, 1e-12))
            for i, j in enumerate(positions)
        ]
        draw.line(points, fill=color, width=1)


def audio_pair_sheet(
    a: np.ndarray, b: np.ndarray, score: dict[str, Any], rate: float, path: Path
) -> None:
    """Plot aligned crackle envelopes and a short waveform from actual audio."""
    picture = Image.new("RGB", (1280, 620), (15, 18, 22))
    draw = ImageDraw.Draw(picture)
    for row, band in enumerate(AUDIO_BANDS):
        signals = [
            aligned_audio(filtered_band(a, rate, band), rate, 0),
            aligned_audio(
                filtered_band(b, rate, band), rate, score.get("offset_samples", 0)
            ),
        ]
        top = row * 200 + 30
        draw.text(
            (20, top - 20),
            f"{band[0]}-{band[1]} Hz | 8s peak envelope | A blue / B orange",
            fill="white",
        )
        draw_signals(draw, signal_envelopes(signals), top + 140, 130)
        for second in range(0, SECONDS + 1, 2):
            draw.text((40 + second * 150, top + 145), str(second) + "s", fill="white")
    size = round(0.08 * rate * AUDIO_SUBSAMPLES)
    draw.text(
        (20, 415),
        "Aligned high-band first 80ms waveform | common scaling",
        fill="white",
    )
    draw_signals(draw, [s[:size] for s in signals], 510, 70)
    picture.save(path, quality=90)


def load_auditor() -> ModuleType:
    """Load the pinned sibling audit module without relying on the working directory."""
    spec = importlib.util.spec_from_file_location(
        "bounded_fireplace_audit", Path(__file__).with_name("audit_fireplace_media.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PairContext:
    """Hold one source and its bounded CI workspace."""

    def __init__(
        self, audit: ModuleType, source: Path, roi: list[float], output: Path
    ) -> None:
        """Keep decoding paths explicit and separate from public runtime paths."""
        self.audit, self.source, self.roi, self.output = audit, source, roi, output
        self.work = source.parent

    def decode(self, position: float, track: str, label: str) -> np.ndarray:
        """Decode nine seconds from the original source with a short leading margin."""
        target = self.work / (
            label + (".f32" if track == "audio_analysis" else ".gray")
        )
        arguments = [
            *self.audit.ffmpeg(),
            "-ss",
            str(max(0, position - PADDING)),
            "-i",
            str(self.source),
            "-t",
            str(SECONDS + 2 * PADDING),
        ]
        if track == "audio_analysis":
            arguments += [
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(AUDIO_RATE),
                "-af",
                "highpass=f=120,highpass=f=120",
                "-f",
                "f32le",
                str(target),
            ]
        else:
            x, y, w, h = self.roi
            arguments += [
                "-an",
                "-vf",
                f"crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=96:54,format=gray",
                "-fps_mode",
                "passthrough",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                str(target),
            ]
        self.audit.run("native-pair-" + label, arguments, self.output, 60)
        if track == "audio_analysis":
            return np.fromfile(target, dtype="<f4")
        return np.fromfile(target, dtype=np.uint8).reshape(-1, 54, 96)


def motion_pair(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Compare temporal fire changes while excluding the fixed wall and grate."""
    da, db = (
        np.diff(a.astype(np.float32), axis=0),
        np.diff(b.astype(np.float32), axis=0),
    )
    da, db = da.reshape(len(da), -1), db.reshape(len(db), -1)
    rms = np.sqrt(np.mean(np.concatenate([da, db]) ** 2, axis=0))
    indices = np.argsort(rms)[-128:]
    return da[:, indices], db[:, indices]


def pair_sheet(
    a: np.ndarray, b: np.ndarray, score: dict[str, Any], rate: float, path: Path
) -> None:
    """Show four aligned native-frame pairs for direct visual inspection."""
    image = Image.new("RGB", (1280, 420), (12, 12, 12))
    draw = ImageDraw.Draw(image)
    first = round(PADDING * rate)
    second = first + score.get("offset_samples", 0)
    for column in range(BLOCKS):
        for row, (frames, start) in enumerate([(a, first), (b, second)]):
            frame = frames[min(len(frames) - 1, start + round(column * 2 * rate))]
            image.paste(
                Image.fromarray(frame).convert("RGB").resize((320, 180)),
                (column * 320, row * 210),
            )
            draw.text(
                (column * 320 + 5, row * 210 + 183),
                f"{'A' if row == 0 else 'B'} +{column * 2}s",
                fill="white",
            )
    image.save(path, quality=90)


def decoded_diagnostics(
    a: np.ndarray, b: np.ndarray, output: Path, ident: str
) -> dict[str, Any]:
    """Expose native sample geometry and consecutive frames for independent review."""
    details = {}
    for label, frames in [("a", a), ("b", b)]:
        signed = frames.astype(np.float64)
        changes = np.diff(signed, axis=0)
        details[label] = {
            "frames": len(frames),
            "shape": list(frames.shape),
            "dtype": str(frames.dtype),
            "first_frame_mean": np.mean(signed[:32], axis=(1, 2)).tolist(),
            "first_frame_std": np.std(signed[:32], axis=(1, 2)).tolist(),
            "signed_change_range": [float(changes.min()), float(changes.max())],
            "signed_change_rms": float(np.sqrt(np.mean(changes**2))),
            "two_frame_change_rms": float(
                np.sqrt(np.mean(np.diff(signed[::2], axis=0) ** 2))
            ),
        }
        sheet = Image.new("RGB", (960, 440), (12, 12, 12))
        draw = ImageDraw.Draw(sheet)
        for index, frame in enumerate(frames[:24]):
            x, y = (index % 6) * 160, (index // 6) * 110
            sheet.paste(Image.fromarray(frame).convert("RGB").resize((160, 90)), (x, y))
            draw.text((x + 3, y + 92), str(index), fill="white")
        sheet.save(output / "review" / f"{ident}-{label}-consecutive.jpg", quality=90)
    x, y = motion_pair(a, b[::-1])
    count = min(len(x), len(y))
    details["reversed_second_window_control"] = sustained_score(
        x[:count], y[:count], 0.96
    )
    return details


def restore_lead_in(samples: np.ndarray, position: float, rate: float) -> np.ndarray:
    """Keep the desired start at PADDING even when input seeking clamps at zero."""
    missing = round(max(0.0, PADDING - position) * rate)
    if missing == 0:
        return samples
    widths = [(missing, 0)] + [(0, 0)] * (samples.ndim - 1)
    return np.pad(samples, widths, mode="edge")


def verify_match(
    context: PairContext, match: dict[str, Any], track: str, fps: float
) -> dict[str, Any]:
    """Recheck one coarse hit from the unchanged, checksummed source tracks."""
    a = context.decode(match["first_start_seconds"], track, "a")
    b = context.decode(match["second_start_seconds"], track, "b")
    rate = AUDIO_RATE if track == "audio_analysis" else fps
    a = restore_lead_in(a, match["first_start_seconds"], rate)
    b = restore_lead_in(b, match["second_start_seconds"], rate)
    x, y = (a, b) if track == "audio_analysis" else motion_pair(a, b)
    result = best_alignment(x, y, rate, track)
    result.update(
        {
            "coarse": match,
            "sample_rate": rate,
            "refined_lag_seconds": match["lag_seconds"]
            + result.get("offset_seconds", 0),
            "window_seconds": SECONDS,
            "method": "4 consecutive demeaned 2s blocks; every block must pass",
        }
    )
    if track == "audio_analysis":
        result["audio_filter"] = (
            "two cascaded 120Hz high-pass filters; decoded mono at16kHz; "
            "1/8-sample phase alignment; separate 120-1500Hz and 1500-7000Hz checks"
        )
        path = (
            context.output
            / "review"
            / (
                context.source.parent.name
                + "-"
                + str(match["lag_seconds"])
                + "-audio-pairs.jpg"
            )
        )
        audio_pair_sheet(a, b, result, rate, path)
        result["audio_pair_sheet"] = path.name
    else:
        path = (
            context.output
            / "review"
            / (
                context.source.parent.name
                + "-"
                + str(match["lag_seconds"])
                + "-native-pairs.jpg"
            )
        )
        pair_sheet(a, b, result, rate, path)
        result["native_pair_sheet"] = path.name
        diagnosis = context.output / (
            context.source.parent.name + "-decoded-diagnostics.json"
        )
        if not diagnosis.exists():
            data = decoded_diagnostics(a, b, context.output, context.source.parent.name)
            context.audit.save(diagnosis, data)
    return result


def load_page_validator() -> ModuleType:
    """Share the exact per-page completeness checks with the coverage union."""
    spec = importlib.util.spec_from_file_location(
        "fireplace_page_contract", Path(__file__).with_name("merge_fireplace_pages.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def require_receipt_binding(
    audit: ModuleType, manifest: Path, receipt: dict[str, Any]
) -> None:
    """Reject a prior from another proposer, source revision or manifest."""
    expected = {
        "analysis_source_sha": os.environ.get(
            "ANALYSIS_SOURCE_SHA", os.environ.get("GITHUB_SHA")
        ),
        "script_sha256": audit.sha256(audit.__file__),
        "manifest_sha256": audit.sha256(manifest),
        "runner_environment": "github-hosted",
    }
    if not expected["analysis_source_sha"] or any(
        receipt.get(key) != value for key, value in expected.items()
    ):
        message = "Prior proposer, source revision, manifest or hosted origin differs"
        raise ValueError(message)


def require_prior_binding(candidate: dict[str, Any], prior: dict[str, Any]) -> None:
    """Require full timelines and a valid bounded page on the same source bytes."""
    old = prior.get("provenance", {})
    keys = ("id", "input_files", "source_range_seconds", "fire_roi")
    if not candidate.get("input_files") or any(
        old.get(k) != candidate.get(k) for k in keys
    ):
        message = (
            "Prior receipt does not bind the same input bytes, ROI and source range"
        )
        raise ValueError(message)
    allowed = {
        "requires_native_confirmation",
        "awaiting_manual_capture_and_room_review",
        "awaiting_remaining_lag_pages",
    }
    if (
        prior.get("status") not in allowed
        or prior.get("manual_review_media_complete") is not True
    ):
        message = "Prior analysis or required review media is incomplete"
        raise ValueError(message)
    duration = prior.get("source", {}).get("duration_seconds")
    if (
        type(duration) not in (int, float)
        or not math.isfinite(duration)
        or duration <= 0
    ):
        message = "Prior source duration is incomplete"
        raise ValueError(message)
    pages = load_page_validator()
    for track in ["video_analysis", "audio_analysis"]:
        scan = prior.get(track, {})
        index = scan.get("lag_page_index")
        if type(index) is not int or index < 0:
            message = "Prior bounded page index is missing or invalid"
            raise ValueError(message)
        pages.validate_scan(scan, index, duration)


def confirmation_outcome(
    checks: list[dict[str, Any]],
    minimum_repeat: float,
    *,
    coverage_complete: bool = True,
) -> dict[str, Any]:
    """Keep observed allowed long repetitions distinct from prohibited short ones."""
    lags = [x["refined_lag_seconds"] for x in checks if x["confirmed"]]
    short = [lag for lag in lags if lag < minimum_repeat]
    status = "confirmed_long_repeat" if lags else "coarse_hits_not_confirmed"
    if not coverage_complete:
        status = "awaiting_remaining_lag_pages"
    if short:
        status = "confirmed_short_repeat"
    return {
        "status": status,
        "proposal_coverage_complete": coverage_complete,
        "confirmed_shortest_lag_seconds": min(lags, default=None),
        "confirmed_prohibited_shortest_lag_seconds": min(short, default=None),
    }


def verify_source(
    audit: ModuleType, candidate: dict[str, Any], prior: dict[str, Any], output: Path
) -> dict[str, Any]:
    """Confirm all stored proposals without treating coarse correlation as proof."""
    require_prior_binding(candidate, prior)
    fps = audit.video_rate(prior["source"])
    work = output / "work" / candidate["id"]
    work.mkdir()
    source, _ = audit.private_source(candidate, work, output)
    context = PairContext(audit, source, candidate["fire_roi"], output)
    result = {
        "id": candidate["id"],
        "approved_for_catalog": False,
        "native_fps": fps,
        "tracks": {},
    }
    for track in ["video_analysis", "audio_analysis"]:
        matches = prior[track].get("matches", [])
        result["tracks"][track] = {
            "coarse_proposals": len(matches),
            "coarse_list_may_be_truncated": prior[track].get(
                "matches_truncated", len(matches) == COARSE_LIMIT
            ),
            "lag_search_limited": prior[track]["lag_search_limited"],
            "lag_page_index": prior[track]["lag_page_index"],
            "lag_page_count": prior[track]["lag_page_count"],
            "checks": [],
        }
        for match in matches:
            result["tracks"][track]["checks"].append(
                verify_match(context, match, track, fps)
            )
    checks = [m for track in result["tracks"].values() for m in track["checks"]]
    complete = not any(
        track["lag_search_limited"] for track in result["tracks"].values()
    )
    result.update(
        confirmation_outcome(
            checks, audit.MIN_REPEAT_SECONDS, coverage_complete=complete
        )
    )
    result["input_binding_verified"] = True
    audit.save(output / (candidate["id"] + "-confirmation.json"), result)
    audit.report(
        {
            "id": candidate["id"],
            "status": result["status"],
            "confirmed_shortest_lag_seconds": result["confirmed_shortest_lag_seconds"],
        }
    )
    return result


def previous_result(previous: dict[str, Any], ident: str) -> dict[str, Any]:
    """Keep a missing source distinct from a changed-byte binding failure."""
    if ident not in previous:
        message = "No prior result for this candidate id"
        raise ValueError(message)
    return previous[ident]


def main() -> int:
    """Run only the necessary paired confirmation inside genuine hosted CI."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ["manifest", "input-directory", "prior-receipt", "output"]:
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    if (
        os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.environ.get("GITHUB_ACTIONS") != "true"
    ):
        message = "Native media confirmation requires genuine hosted GitHub CI"
        raise SystemExit(message)
    audit = load_auditor()
    os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    audit.CONTEXT.deadline = time.monotonic() + 1200
    audit.CONTEXT.input_dir = args.input_directory
    args.output.mkdir()
    for name in ["work", "logs", "review"]:
        (args.output / name).mkdir()
    audit.CONTEXT.log_dir = args.output / "logs"
    candidates = json.loads(args.manifest.read_text())["candidates"]
    prior = json.loads(args.prior_receipt.read_text())
    previous = {item["id"]: item for item in prior["results"]}
    receipt = {
        "analysis_source_sha": os.environ.get(
            "ANALYSIS_SOURCE_SHA", os.environ.get("GITHUB_SHA")
        ),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "script_sha256": audit.sha256(__file__),
        "prior_receipt_sha256": audit.sha256(args.prior_receipt),
        "input_manifest_sha256": audit.sha256(args.manifest),
        "input_files": [f for item in candidates for f in item.get("input_files", [])],
        "limits": {"threads": 2, "work_bytes": audit.MAX_BYTES, "wall_seconds": 1200},
        "approved_for_catalog": False,
        "results": [],
    }
    for candidate in candidates:
        try:
            require_receipt_binding(audit, args.manifest, prior)
            result = verify_source(
                audit,
                candidate,
                previous_result(previous, candidate["id"]),
                args.output,
            )
            result["proposer_binding_verified"] = True
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            result = {
                "id": candidate["id"],
                "status": "blocked",
                "approved_for_catalog": False,
                "error_class": type(exc).__name__,
                "error": str(exc),
            }
            audit.save(args.output / (candidate["id"] + "-confirmation.json"), result)
        receipt["results"].append(result)
        audit.save(args.output / "confirmation-receipt.json", receipt)
    return int(any(r["status"] == "blocked" for r in receipt["results"]))


if __name__ == "__main__":
    raise SystemExit(main())
