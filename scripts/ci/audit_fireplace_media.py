#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Bounded, full-timeline repeat evidence; never automatically approve provenance."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType
    from typing import Any
import numpy as np
from PIL import Image, ImageDraw
from scipy.fft import irfft, next_fast_len, rfft
from scipy.signal import find_peaks

THREADS = 2
MAX_BYTES = 2 * 1024**3
FPS = 4
RATE = 1000
WINDOW_SECONDS = 8
MIN_REPEAT_SECONDS = 3600
MAX_CANDIDATES = 2
MIN_ACTIVE_PIXELS = 8
MOTION_FLOOR = 2.0
SIGNAL_FLOOR = 1e-6
CORRELATION_EPSILON = 1e-12
WINDOW_EPSILON = 1e-10
HEARTBEAT_SECONDS = 20
DURATION_TOLERANCE = 5
RANGE_ENDPOINTS = 2
COARSE_PROPOSAL_THRESHOLD = 0.4
MAX_LAG_CANDIDATES = 64


class AuditContext:
    """Keep one audit's resource limits and paths together."""

    deadline: float = float("inf")
    log_dir: Path | None = None
    input_dir: Path | None = None
    sequence: int = 0


CONTEXT = AuditContext()


def report(data: dict[str, Any]) -> None:
    """Emit one JSON progress event for the CI log."""
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


def sha256(path: str | Path) -> str:
    """Hash the complete byte stream used as analysis input."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024**2):
            digest.update(chunk)
    return digest.hexdigest()


def save(path: str | Path, data: dict[str, Any]) -> None:
    """Write a machine-readable receipt without non-finite JSON numbers."""
    target = Path(path)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    temporary.replace(target)


def sums(values: np.ndarray, width: int) -> np.ndarray:
    """Compute every contiguous window sum with bounded array work."""
    acc = np.concatenate(([0.0], np.cumsum(values, dtype=np.float64)))
    return acc[width:] - acc[:-width]


def autocorrelation(
    features: np.ndarray, rate: float, maximum_lag: int
) -> list[tuple[int, float]]:
    """Propose candidate offsets using normalized full-sequence correlation."""
    n = len(features)
    if features.ndim == 1:
        features = features[:, None]
    spectrum = rfft(features, n=next_fast_len(2 * n), axis=0, workers=THREADS)
    power = np.sum(spectrum.real**2 + spectrum.imag**2, axis=1)
    ac = irfft(power, n=next_fast_len(2 * n), workers=THREADS)[: maximum_lag + 1]
    energy = np.sum(features * features, axis=1)
    prefix = np.concatenate(([0.0], np.cumsum(energy, dtype=np.float64)))
    lag = np.arange(maximum_lag + 1)
    denominator = np.sqrt(prefix[n - lag] * (prefix[n] - prefix[lag]))
    correlation = np.divide(
        ac, denominator, out=np.zeros_like(ac), where=denominator > CORRELATION_EPSILON
    )
    peaks, _ = find_peaks(correlation, distance=max(1, int(rate * 0.2)))
    peaks = peaks[peaks >= max(1, int(rate))]
    ranked = sorted(peaks, key=lambda x: float(correlation[x]), reverse=True)[:24]
    return [(int(lag), float(correlation[lag])) for lag in ranked]


def candidate_lags(
    features: np.ndarray, rate: float, maximum: int, width: int
) -> dict[int, float]:
    """Search both sub-hour offsets and the complete available timeline."""
    candidates = {}
    short_limit = min(maximum, int((MIN_REPEAT_SECONDS - 0.001) * rate))
    for limit in sorted({short_limit, maximum}):
        candidates.update(autocorrelation(features, rate, limit))
    block = int(300 * rate)
    for start in range(0, len(features), block):
        segment = features[start : start + block]
        limit = min(len(segment) - width - 1, maximum)
        if limit > rate:
            for lag, score in autocorrelation(segment, rate, limit)[:4]:
                candidates[lag] = max(score, candidates.get(lag, -1))
    return candidates


def sequence_repeats(
    features: np.ndarray, rate: float, threshold: float, *, page_index: int = 0
) -> dict[str, Any]:
    """Verify candidate offsets against moving or audible eight-second sequences."""
    if type(page_index) is not int or page_index < 0:
        message = "Lag page must be a nonnegative integer"
        raise ValueError(message)
    n = len(features)
    width = int(WINDOW_SECONDS * rate)
    maximum = n - width - 1
    if maximum < rate:
        return {"status": "insufficient_coverage", "matches": []}
    candidates = candidate_lags(features, rate, maximum, width)
    ranked = sorted(candidates, key=lambda lag: (-candidates[lag], lag))
    offset = page_index * MAX_LAG_CANDIDATES
    selected = ranked[offset : offset + MAX_LAG_CANDIDATES]
    if features.ndim == 1:
        features = features[:, None]
    matches = []
    largest_window_score = -1.0
    for lag in selected:
        a, b = features[:-lag], features[lag:]
        dot = sums(np.sum(a * b, axis=1), width)
        ea = sums(np.sum(a * a, axis=1), width)
        eb = sums(np.sum(b * b, axis=1), width)
        denominator = np.sqrt(np.maximum(ea * eb, 0))
        scores = np.divide(
            dot, denominator, out=np.zeros_like(dot), where=denominator > WINDOW_EPSILON
        )
        # Do not call silence or a motionless wall a repeated sequence.
        valid = (ea > width * 1e-7) & (eb > width * 1e-7)
        scores[~valid] = 0
        best = int(np.argmax(scores))
        score = float(scores[best])
        largest_window_score = max(largest_window_score, score)
        if score >= threshold:
            matches.append(
                {
                    "lag_seconds": round(lag / rate, 6),
                    "first_start_seconds": round(best / rate, 6),
                    "second_start_seconds": round((best + lag) / rate, 6),
                    "window_seconds": WINDOW_SECONDS,
                    "sequence_correlation": round(min(score, 1.0), 7),
                }
            )
    matches.sort(key=lambda x: x["lag_seconds"])
    return {
        "status": "repeat_detected" if matches else "no_repeat_detected",
        "matches": matches,
        "matches_truncated": False,
        "samples": n,
        "sample_rate": rate,
        "full_timeline_seconds": n / rate,
        "maximum_lag_seconds": maximum / rate,
        "candidate_lags_checked": len(selected),
        "candidate_lags_proposed": len(candidates),
        "candidate_lags_samples": ranked,
        "checked_lags_samples": selected,
        "lag_page_index": page_index,
        "lag_page_size": MAX_LAG_CANDIDATES,
        "lag_page_count": max(
            1, (len(ranked) + MAX_LAG_CANDIDATES - 1) // MAX_LAG_CANDIDATES
        ),
        "lag_search_limited": len(selected) < len(candidates),
        "decision_role": (
            "proposal_only; native confirmation and manual review required"
        ),
        "largest_window_correlation": round(largest_window_score, 7),
        "threshold": threshold,
        "minimum_matched_sequence_seconds": WINDOW_SECONDS,
        "scope": (
            "near-identical moving/sound sequences; global lag search "
            "plus local 5-minute segments"
        ),
        "limitations": [
            (
                "No mathematical proof of absence of all edited, "
                "retimed or layered repeats."
            ),
            (
                "Video subframe periods may be detected at a "
                "multiple of their base period."
            ),
            (
                "This detector does not decide whether a scene "
                "was camera-recorded or synthetic."
            ),
        ],
    }


def video_repeats(
    frames: np.ndarray, fps: float, *, page_index: int = 0
) -> dict[str, Any]:
    """Exclude static pixels before comparing temporal fire motion."""
    difference = np.diff(frames.astype(np.float32), axis=0).reshape(len(frames) - 1, -1)
    rms = np.sqrt(np.mean(difference * difference, axis=0))
    indices = np.argsort(rms)[-min(64, len(rms)) :]
    indices = indices[rms[indices] > MOTION_FLOOR]
    if len(indices) < MIN_ACTIVE_PIXELS:
        return {
            "status": "insufficient_motion",
            "matches": [],
            "active_pixels": len(indices),
        }
    features = difference[:, indices] / np.maximum(rms[indices], 2.0)
    result = sequence_repeats(
        features, fps, COARSE_PROPOSAL_THRESHOLD, page_index=page_index
    )
    result["active_pixels"] = len(indices)
    result["feature"] = (
        "temporally integrated fire ROI, signed changing pixels; static pixels excluded"
    )
    return result


def audio_repeats(
    samples: np.ndarray, rate: float, *, page_index: int = 0
) -> dict[str, Any]:
    """Compare the independently decoded audio waveform across the full timeline."""
    samples = np.asarray(samples, dtype=np.float32)
    samples = samples - np.mean(samples)
    if float(np.std(samples)) < SIGNAL_FLOOR:
        return {"status": "insufficient_signal", "matches": []}
    result = sequence_repeats(
        samples, rate, COARSE_PROPOSAL_THRESHOLD, page_index=page_index
    )
    result["feature"] = (
        "independent decoded mono waveform; no comparison to video fingerprints"
    )
    return result


def stop_child(child: subprocess.Popen) -> None:
    """Stop only the process group started by this audit."""
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)


def owned_media_bytes(output_dir: Path) -> int:
    """Count private inputs and intermediate media against the disk budget."""
    roots = [output_dir / "work"]
    if CONTEXT.input_dir is not None:
        roots.append(CONTEXT.input_dir)
    total = 0
    for root in roots:
        for path in root.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                continue  # A downloader may atomically rename its own partial file.
    return total


def monitor(
    child: subprocess.Popen,
    label: str,
    path: Path,
    output_dir: Path,
    budget: tuple[float, int],
) -> None:
    """Enforce wall-clock, log-size, and owned-media limits for a child process."""
    started, timeout = budget
    deadline = min(CONTEXT.deadline, started + timeout)
    heartbeat = started
    while child.poll() is None:
        if time.monotonic() > deadline:
            message = label + " timeout"
            raise TimeoutError(message)
        if path.stat().st_size > 4 * 1024**2:
            message = label + " log exceeded 4 MiB"
            raise RuntimeError(message)
        size = owned_media_bytes(output_dir)
        if size > MAX_BYTES:
            message = "Owned media and work files exceeded 2 GiB"
            raise RuntimeError(message)
        if time.monotonic() - heartbeat > HEARTBEAT_SECONDS:
            report(
                {"stage": label, "elapsed_seconds": round(time.monotonic() - started)}
            )
            heartbeat = time.monotonic()
        time.sleep(0.25)


def run(
    label: str,
    arguments: list[str],
    output_dir: Path,
    timeout: int = 600,
    *,
    stdout_path: Path | None = None,
) -> str:
    """Run a trusted media tool with CPU, memory, file, and time limits."""
    if time.monotonic() >= CONTEXT.deadline:
        message = "Audit wall-clock budget exhausted"
        raise TimeoutError(message)
    CONTEXT.sequence += 1
    logs = CONTEXT.log_dir or output_dir
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / (str(CONTEXT.sequence).zfill(2) + "-" + label + ".log")
    cpus = ",".join(map(str, sorted(os.sched_getaffinity(0))[:THREADS]))
    argv = [
        "prlimit",
        "--as=" + str(4 * 1024**3),
        "--cpu=2400",
        "--fsize=" + str(1024**3),
        "--",
        "taskset",
        "-c",
        cpus,
        *arguments,
    ]
    started = time.monotonic()
    report({"stage": label, "status": "started"})
    with ExitStack() as stack:
        log = stack.enter_context(path.open("wb"))
        standard_output = (
            stack.enter_context(stdout_path.open("wb")) if stdout_path else log
        )
        # Fixed trusted tools and argv arrays; shell execution is never used.
        child = subprocess.Popen(  # noqa: S603
            argv,
            stdout=standard_output,
            stderr=log,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            monitor(child, label, path, output_dir, (started, timeout))
        finally:
            stop_child(child)
    report(
        {
            "stage": label,
            "exit_code": child.returncode,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    )
    if child.returncode:
        message = (
            label
            + " exit "
            + str(child.returncode)
            + ": "
            + path.read_text(errors="replace")[-1800:]
        )
        raise RuntimeError(message)
    return (stdout_path or path).read_text(errors="replace")


def ffmpeg() -> list[str]:
    """Build shared arguments for bounded, noninteractive FFmpeg work."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-y",
        "-threads",
        "2",
        "-filter_threads",
        "2",
        "-filter_complex_threads",
        "2",
    ]


def probe_media(source: Path, output: Path, destination: Path) -> dict[str, Any]:
    """Keep ffprobe's JSON separate from diagnostic stderr."""
    return json.loads(
        run(
            "probe-" + destination.parent.name + "-" + destination.stem,
            [
                "ffprobe",
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(source),
            ],
            output,
            30,
            stdout_path=destination,
        )
    )


def video_rate(probe: dict[str, Any]) -> float:
    """Require a finite native frame rate before motion alignment."""
    stream = next((s for s in probe["streams"] if s["codec_type"] == "video"), None)
    if stream is None:
        message = "A video stream is required"
        raise ValueError(message)
    try:
        rate = float(Fraction(stream.get("avg_frame_rate", "0/0")))
    except (ValueError, ZeroDivisionError, TypeError) as exc:
        message = "A finite native video frame rate is required"
        raise ValueError(message) from exc
    if not math.isfinite(rate) or rate <= 0:
        message = "A finite native video frame rate is required"
        raise ValueError(message)
    return rate


def decode_video(
    source: Path,
    destination: Path,
    roi: list[float],
    output_dir: Path,
    duration_seconds: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Decode the selected timeline directly into motion and room samples."""
    bounds = ["-t", str(duration_seconds)] if duration_seconds is not None else []
    x, y, w, h = roi
    fire, room = destination / "fire.gray", destination / "room.rgb"
    native_fps = video_rate(
        probe_media(source, output_dir, destination / "decode-probe.json")
    )
    # Integrate native frames BEFORE sampling. Point sampling discards off-grid
    # repeated motion completely; a half-second box retains shared frame evidence.
    integration_frames = max(2, math.ceil(native_fps / FPS) * 2)
    graph = (
        "[0:v]split=2[f][r];"
        f"[f]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=64:36,format=gray,tmix=frames={integration_frames},fps={FPS}[fire];"
        "[r]fps=1/30,scale=320:180,format=rgb24[room]"
    )
    run(
        "decode-full-video",
        [
            *ffmpeg(),
            "-i",
            str(source),
            "-filter_complex",
            graph,
            "-map",
            "[fire]",
            "-an",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            *bounds,
            str(fire),
            "-map",
            "[room]",
            "-an",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            *bounds,
            str(room),
        ],
        output_dir,
        1200,
    )
    return np.fromfile(fire, dtype=np.uint8).reshape(-1, 36, 64), np.fromfile(
        room, dtype=np.uint8
    ).reshape(-1, 180, 320, 3)


def decode_audio(
    source: Path,
    destination: Path,
    output_dir: Path,
    duration_seconds: float | None = None,
) -> np.ndarray:
    """Decode the selected audio track separately from visual analysis."""
    bounds = ["-t", str(duration_seconds)] if duration_seconds is not None else []
    target = destination / "audio.f32"
    run(
        "decode-full-audio",
        [
            *ffmpeg(),
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "f32le",
            *bounds,
            str(target),
        ],
        output_dir,
        300,
    )
    return np.fromfile(target, dtype="<f4")


def review_room(
    frames: np.ndarray, roi: list[float], directory: Path, ident: str
) -> dict[str, Any]:
    """Save timeline frames and a change map for manual capture review."""
    chosen = np.unique(
        np.linspace(0, len(frames) - 1, min(24, len(frames))).astype(int)
    )
    sheet = Image.new(
        "RGB", (4 * 320, int(np.ceil(len(chosen) / 4)) * 204), (16, 16, 16)
    )
    draw = ImageDraw.Draw(sheet)
    for pos, index in enumerate(chosen):
        x, y = (pos % 4) * 320, (pos // 4) * 204
        sheet.paste(Image.fromarray(frames[index]), (x, y))
        draw.text(
            (x + 5, y + 183),
            f"~{index * 30 // 60:03d}:{index * 30 % 60:02d}",
            fill=(245, 245, 245),
        )
    target = directory / (ident + "-whole-timeline.jpg")
    sheet.save(target, quality=88)
    gray = frames.astype(np.float32).mean(axis=3)
    motion = np.std(np.diff(gray, axis=0), axis=0)
    heat = np.clip(motion * 8, 0, 255).astype(np.uint8)
    Image.fromarray(heat).save(directory / (ident + "-room-change-map.png"))
    x, y, w, h = roi
    outside = np.ones((180, 320), bool)
    outside[int(y * 180) : int((y + h) * 180), int(x * 320) : int((x + w) * 320)] = (
        False
    )
    return {
        "contact_sheet": target.name,
        "room_samples": len(frames),
        "room_sample_step_seconds": 30,
        "thumbnail_timestamp_uncertainty_seconds": 15,
        "outside_fire_pixels_with_temporal_change_gt_1": (
            float(np.mean(motion[outside] > 1)) if np.any(outside) else None
        ),
        "interpretation": (
            "A low value warrants manual still-composite "
            "review; it is not an AI verdict."
        ),
    }


def review_matches(
    result: dict[str, Any], source: Path, output: Path, ident: str
) -> None:
    """Export bounded pairs of matched sequences for direct comparison."""
    for track in ["video_analysis", "audio_analysis"]:
        matches = result[track].get("matches", [])
        if not matches:
            continue
        match = matches[0]
        for position, label in [
            (match["first_start_seconds"], "a"),
            (match["second_start_seconds"], "b"),
        ]:
            run(
                "review-match",
                [
                    *ffmpeg(),
                    "-ss",
                    str(position),
                    "-i",
                    str(source),
                    "-t",
                    "8",
                    "-vf",
                    "scale=640:-2",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "24",
                    "-threads",
                    "2",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "96k",
                    "-ac",
                    "2",
                    str(
                        output / "review" / (ident + "-" + track + "-" + label + ".mp4")
                    ),
                ],
                output,
                60,
            )


def validate_input_files(items: list[dict[str, Any]], directory: Path) -> list[Path]:
    """Reject changed bytes and paths outside the private input directory."""
    paths = []
    directory = Path(directory).resolve()
    for item in items:
        path = directory / item["filename"]
        if path.resolve().parent != directory or path.is_symlink():
            message = "Input must be an owned regular file in the input directory"
            raise ValueError(message)
        if path.stat().st_size != item["bytes"]:
            message = "Input byte length does not match the manifest"
            raise ValueError(message)
        if sha256(path) != item["sha256"]:
            message = "Input SHA256 does not match the manifest"
            raise ValueError(message)
        paths.append(path)
    return paths


def load_page_validator() -> ModuleType:
    """Use the same fail-closed receipt contract at audit and confirmation."""
    spec = importlib.util.spec_from_file_location(
        "fireplace_page_contract", Path(__file__).with_name("merge_fireplace_pages.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validated_prefix(span: Any) -> float:
    """Reject ambiguous JSON types before a declared prefix reaches file access."""
    valid_shape = isinstance(span, list) and len(span) == RANGE_ENDPOINTS
    if not valid_shape or not all(type(value) in (int, float) for value in span):
        message = "Only an explicit positive numeric prefix from time zero is supported"
        raise ValueError(message)
    end = load_page_validator().finite_number(span[1], "source range endpoint")
    if span[0] != 0 or end <= 0:
        message = "Only an explicit positive prefix from time zero is supported"
        raise ValueError(message)
    return end


def select_source_range(candidate: dict[str, Any], source: Path, output: Path) -> Path:
    """Record a precise analysis prefix while keeping the source bytes unchanged."""
    span = candidate.get("source_range_seconds")
    if span is None:
        return source
    validated_prefix(span)
    record = {
        "source_range_seconds": span,
        "parent_source_sha256": sha256(source),
        "source_reencoded": False,
        "selection_method": "Exact output time bounds on each decoded analysis stream",
    }
    save(output / (candidate.get("id", "selected-source") + "-range.json"), record)
    report(record)
    return source


def selected_duration(candidate: dict[str, Any], container_duration: float) -> float:
    """Bound analysis to the declared prefix, never to a rounded mux duration."""
    span = candidate.get("source_range_seconds")
    if not math.isfinite(container_duration) or container_duration <= 0:
        message = "Source duration must be finite and positive"
        raise ValueError(message)
    if span is None:
        return container_duration
    duration = validated_prefix(span)
    if duration > container_duration:
        message = "Selected prefix exceeds the complete source duration"
        raise ValueError(message)
    return duration


def private_source(
    candidate: dict[str, Any], work: Path, output: Path
) -> tuple[Path, dict[str, Any]]:
    """Combine verified private tracks without re-encoding before analysis."""
    if CONTEXT.input_dir is None:
        message = "Private input manifest requires --input-directory"
        raise ValueError(message)
    video, audio = validate_input_files(candidate["input_files"], CONTEXT.input_dir)
    source = work / "source.mkv"
    run(
        "mux-input-copy-only",
        [
            *ffmpeg(),
            "-i",
            str(video),
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
            str(source),
        ],
        output,
        120,
    )
    return select_source_range(candidate, source, output), candidate["input_metadata"]


def obtain_source(
    candidate: dict[str, Any], work: Path, output: Path
) -> tuple[Path, dict[str, Any]]:
    """Acquire either verified private tracks or normal public playback."""
    if candidate.get("input_files"):
        return private_source(candidate, work, output)
    run(
        "download-" + candidate["id"],
        [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-playlist",
            "--socket-timeout",
            "20",
            "--retries",
            "1",
            "--fragment-retries",
            "1",
            "--concurrent-fragments",
            "1",
            "--max-filesize",
            "900M",
            "--write-info-json",
            "--no-progress",
            "--js-runtimes",
            "node",
            "-f",
            "bv[height<=360][vcodec^=avc1]+ba[abr<=80]/bv[height<=360]+ba/b[height<=360]",
            "--merge-output-format",
            "mkv",
            "-o",
            str(work / "source.%(ext)s"),
            candidate["url"],
        ],
        output,
        420,
    )
    sources = [
        p for p in work.glob("source.*") if p.suffix in {".mkv", ".mp4", ".webm"}
    ]
    if len(sources) != 1:
        message = "Expected exactly one complete downloaded source"
        raise RuntimeError(message)
    return sources[0], json.loads((work / "source.info.json").read_text())


def has_short_repeat(result: dict[str, Any]) -> bool:
    """Identify short-lag proposals that require native confirmation."""
    return any(
        match["lag_seconds"] < MIN_REPEAT_SECONDS for match in result.get("matches", [])
    )


def validate_duration(duration: float, expected: float) -> None:
    """Ensure the media covers the inspected source instead of a partial sample."""
    if (
        not all(math.isfinite(v) and v > 0 for v in (duration, expected))
        or abs(duration - expected) > DURATION_TOLERANCE
    ):
        message = "Full-source duration does not match the inspected public recording"
        raise ValueError(message)


def analyze(
    candidate: dict[str, Any], output: Path, *, lag_page: int = 0
) -> dict[str, Any]:
    """Collect full-timeline evidence without automatically admitting a source."""
    ident = candidate["id"]
    work = output / "work" / ident
    work.mkdir(parents=True)
    result = {
        "id": ident,
        "url": candidate.get("url"),
        "status": "candidate",
        "approved_for_catalog": False,
        "provenance": candidate,
    }
    try:
        source, metadata = obtain_source(candidate, work, output)
        probe = probe_media(source, output, work / "probe.json")
        container_duration = float(probe["format"]["duration"])
        duration = selected_duration(candidate, container_duration)
        validate_duration(duration, float(candidate["duration_seconds"]))
        result["source"] = {
            "sha256": sha256(source),
            "bytes": source.stat().st_size,
            "duration_seconds": duration,
            "container_duration_seconds": container_duration,
            "source_range_seconds": candidate.get("source_range_seconds"),
            "formats": metadata.get("format_id"),
            "title": metadata.get("title"),
            "uploader": metadata.get("uploader"),
            "channel_id": metadata.get("channel_id"),
            "upload_date": metadata.get("upload_date"),
            "streams": probe["streams"],
        }
        frames, room = decode_video(
            source,
            work,
            candidate["fire_roi"],
            output,
            duration_seconds=duration,
        )
        result["video_analysis"] = video_repeats(frames, FPS, page_index=lag_page)
        result["room_review"] = review_room(
            room, candidate["fire_roi"], output / "review", ident
        )
        del frames, room
        sound = decode_audio(source, work, output, duration_seconds=duration)
        result["audio_analysis"] = audio_repeats(sound, RATE, page_index=lag_page)
        del sound
        video = result["video_analysis"]
        audio = result["audio_analysis"]
        result["status"] = (
            "requires_native_confirmation"
            if any(has_short_repeat(r) for r in [video, audio])
            else "awaiting_manual_capture_and_room_review"
        )
        result["proposal_coverage_complete"] = not any(
            r.get("lag_search_limited") for r in [video, audio]
        )
        contract = load_page_validator()
        try:
            for scan in [video, audio]:
                contract.validate_scan(scan, lag_page, duration)
        except ValueError as exc:
            result["status"] = "incomplete_analysis"
            result["analysis_contract_error"] = str(exc)
        try:
            review_matches(result, source, output, ident)
            result["manual_review_media_complete"] = True
        except (OSError, RuntimeError) as exc:
            result["status"] = "incomplete_analysis"
            result["review_export_error_class"] = type(exc).__name__
            result["review_export_error"] = str(exc)
            result["manual_review_media_complete"] = False
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
    ) as exc:
        result["status"] = "blocked"
        result["error"] = str(exc)
    save(output / (ident + "-result.json"), result)
    report(
        {
            "id": ident,
            "status": result["status"],
            "error": result.get("error", "")[:500],
        }
    )
    return result


def main() -> int:
    """Run the requested bounded audit only inside genuine hosted GitHub CI."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--input-directory", type=Path)
    parser.add_argument("--lag-page", type=int, default=0)
    args = parser.parse_args()
    if args.lag_page < 0:
        parser.error("--lag-page must be nonnegative")
    CONTEXT.input_dir = args.input_directory
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        message = "Full-media analysis is restricted to genuine hosted GitHub CI"
        raise SystemExit(message)
    os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:THREADS])
    CONTEXT.deadline = time.monotonic() + 1500
    output = args.output
    output.mkdir(exist_ok=False)
    for name in ["work", "review", "logs"]:
        (output / name).mkdir()
    CONTEXT.log_dir = output / "logs"
    candidates = json.loads(args.manifest.read_text())["candidates"]
    if len(candidates) > MAX_CANDIDATES:
        message = "At most two sources per bounded run"
        raise SystemExit(message)
    receipt = {
        "created_at": datetime.now(UTC).isoformat(),
        "sha": os.environ.get("GITHUB_SHA"),
        "analysis_source_sha": os.environ.get(
            "ANALYSIS_SOURCE_SHA", os.environ.get("GITHUB_SHA")
        ),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "runner_environment": os.environ.get("RUNNER_ENVIRONMENT"),
        "script_sha256": sha256(__file__),
        "validator_script_sha256": sha256(
            Path(__file__).with_name("merge_fireplace_pages.py")
        ),
        "manifest_sha256": sha256(args.manifest),
        "lag_page_index": args.lag_page,
        "limits": {"threads": 2, "work_bytes": MAX_BYTES, "script_wall_seconds": 1500},
        "automatically_approved": False,
        "results": [],
    }
    save(output / "receipt.json", receipt)
    for candidate in candidates:
        receipt["results"].append(analyze(candidate, output, lag_page=args.lag_page))
        save(output / "receipt.json", receipt)
    return int(
        any(
            r["status"] in ["blocked", "incomplete_analysis"]
            for r in receipt["results"]
        )
    )


if __name__ == "__main__":
    message = main()
    raise SystemExit(message)
