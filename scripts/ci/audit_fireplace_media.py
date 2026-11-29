#!/usr/bin/env python3
"""Bounded, full-timeline repeat evidence; never automatically approve provenance."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
import numpy as np
from scipy.fft import rfft, irfft, next_fast_len
from scipy.signal import find_peaks
from PIL import Image, ImageDraw

THREADS = 2
MAX_BYTES = 2 * 1024**3
FPS = 4
RATE = 1000
WINDOW_SECONDS = 8
MIN_REPEAT_SECONDS = 3600
DEADLINE = float("inf")
LOG_DIR = None
INPUT_DIR = None
SEQUENCE = 0

def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024**2):
            digest.update(chunk)
    return digest.hexdigest()

def save(path, data):
    Path(path).write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")

def sums(values, width):
    acc = np.concatenate(([0.0], np.cumsum(values, dtype=np.float64)))
    return acc[width:] - acc[:-width]

def autocorrelation(features, rate, maximum_lag):
    n = len(features)
    if features.ndim == 1:
        features = features[:, None]
    spectrum = rfft(features, n=next_fast_len(2*n), axis=0, workers=THREADS)
    power = np.sum(spectrum.real**2 + spectrum.imag**2, axis=1)
    ac = irfft(power, n=next_fast_len(2*n), workers=THREADS)[:maximum_lag + 1]
    energy = np.sum(features * features, axis=1)
    prefix = np.concatenate(([0.0], np.cumsum(energy, dtype=np.float64)))
    lag = np.arange(maximum_lag+1)
    denominator = np.sqrt(prefix[n-lag] * (prefix[n]-prefix[lag]))
    correlation = np.divide(ac, denominator, out=np.zeros_like(ac), where=denominator>1e-12)
    peaks, _ = find_peaks(correlation, distance=max(1, int(rate*0.2)))
    peaks = peaks[peaks >= max(1, int(rate))]
    ranked = sorted(peaks, key=lambda x: float(correlation[x]), reverse=True)[:24]
    return [(int(lag), float(correlation[lag])) for lag in ranked]

def candidate_lags(features, rate, maximum, width):
    candidates = {}
    short_limit = min(maximum, int((MIN_REPEAT_SECONDS-0.001)*rate))
    for limit in sorted({short_limit, maximum}):
        candidates.update(autocorrelation(features, rate, limit))
    block = int(300*rate)
    for start in range(0, len(features), block):
        segment = features[start:start+block]
        limit = min(len(segment)-width-1, maximum)
        if limit > rate:
            for lag, score in autocorrelation(segment, rate, limit)[:4]:
                candidates[lag] = max(score, candidates.get(lag, -1))
    return candidates

def sequence_repeats(features, rate, threshold):
    n = len(features)
    width = int(WINDOW_SECONDS * rate)
    maximum = n-width-1
    if maximum < rate:
        return {"status": "insufficient_coverage", "matches": []}
    candidates = candidate_lags(features, rate, maximum, width)
    if features.ndim == 1:
        features = features[:, None]
    matches = []
    largest_window_score = -1.0
    for lag in sorted(candidates, key=candidates.get, reverse=True)[:64]:
        a, b = features[:-lag], features[lag:]
        dot = sums(np.sum(a*b, axis=1), width)
        ea = sums(np.sum(a*a, axis=1), width)
        eb = sums(np.sum(b*b, axis=1), width)
        denominator = np.sqrt(np.maximum(ea*eb, 0))
        scores = np.divide(dot, denominator, out=np.zeros_like(dot), where=denominator>1e-10)
        # Do not call silence or a motionless wall a repeated sequence.
        valid = (ea > width*1e-7) & (eb > width*1e-7)
        scores[~valid] = 0
        best = int(np.argmax(scores))
        score = float(scores[best])
        largest_window_score = max(largest_window_score, score)
        if score >= threshold:
            matches.append({"lag_seconds": round(lag/rate, 6),
                            "first_start_seconds": round(best/rate, 6),
                            "second_start_seconds": round((best+lag)/rate, 6),
                            "window_seconds": WINDOW_SECONDS,
                            "sequence_correlation": round(min(score, 1.0), 7)})
    matches.sort(key=lambda x: x["lag_seconds"])
    return {"status": "repeat_detected" if matches else "no_repeat_detected",
            "matches": matches[:16], "samples": n, "sample_rate": rate,
            "full_timeline_seconds": n/rate, "maximum_lag_seconds": maximum/rate,
            "candidate_lags_checked": min(len(candidates), 64),
            "largest_window_correlation": round(largest_window_score, 7),
            "threshold": threshold, "minimum_matched_sequence_seconds": WINDOW_SECONDS,
            "scope": "near-identical moving/sound sequences; global lag search plus local 5-minute segments",
            "limitations": ["No mathematical proof of absence of all edited, retimed or layered repeats.",
                            "Video subframe periods may be detected at a multiple of their base period.",
                            "This detector does not decide whether a scene was camera-recorded or synthetic."]}

def video_repeats(frames, fps):
    difference = np.diff(frames.astype(np.float32), axis=0).reshape(len(frames)-1, -1)
    rms = np.sqrt(np.mean(difference*difference, axis=0))
    indices = np.argsort(rms)[-min(64, len(rms)):]
    indices = indices[rms[indices] > 2.0]
    if len(indices) < 8:
        return {"status": "insufficient_motion", "matches": [], "active_pixels": len(indices)}
    features = difference[:, indices] / np.maximum(rms[indices], 2.0)
    result = sequence_repeats(features, fps, 0.96)
    result["active_pixels"] = len(indices)
    result["feature"] = "temporally differenced high-motion fire-ROI pixels; static pixels excluded"
    return result

def audio_repeats(samples, rate):
    samples = np.asarray(samples, dtype=np.float32)
    samples = samples - np.mean(samples)
    if float(np.std(samples)) < 1e-6:
        return {"status": "insufficient_signal", "matches": []}
    result = sequence_repeats(samples, rate, 0.985)
    result["feature"] = "independent decoded mono waveform; no comparison to video fingerprints"
    return result

def stop_child(child):
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)

def owned_media_bytes(output_dir):
    roots = [output_dir/"work"]
    if INPUT_DIR is not None:
        roots.append(INPUT_DIR)
    return sum(p.stat().st_size for root in roots for p in root.rglob("*") if p.is_file())

def monitor(child, label, path, output_dir, started, timeout):
    deadline = min(DEADLINE, started+timeout)
    heartbeat = started
    while child.poll() is None:
        if time.monotonic() > deadline:
            raise TimeoutError(label+" timeout")
        if path.stat().st_size > 4*1024**2:
            raise RuntimeError(label+" log exceeded 4 MiB")
        size = owned_media_bytes(output_dir)
        if size > MAX_BYTES:
            raise RuntimeError("Owned media and work files exceeded 2 GiB")
        if time.monotonic()-heartbeat > 20:
            print(json.dumps({"stage":label,"elapsed_seconds":round(time.monotonic()-started)}),flush=True)
            heartbeat = time.monotonic()
        time.sleep(0.25)

def run(label, arguments, output_dir, timeout=600):
    global SEQUENCE
    if time.monotonic() >= DEADLINE:
        raise TimeoutError("Audit wall-clock budget exhausted")
    SEQUENCE += 1
    logs = LOG_DIR or output_dir
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / (str(SEQUENCE).zfill(2) + "-" + label + ".log")
    cpus = ",".join(map(str, sorted(os.sched_getaffinity(0))[:THREADS]))
    argv = ["prlimit", "--as="+str(4*1024**3), "--cpu=2400",
            "--fsize="+str(1024**3), "--", "taskset", "-c", cpus, *arguments]
    started = time.monotonic()
    print(json.dumps({"stage":label, "status":"started"}), flush=True)
    with path.open("wb") as log:
        child = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            monitor(child, label, path, output_dir, started, timeout)
        finally:
            stop_child(child)
    print(json.dumps({"stage":label, "exit_code":child.returncode,
                      "elapsed_seconds":round(time.monotonic()-started,3)}),flush=True)
    if child.returncode:
        raise RuntimeError(label+" exit "+str(child.returncode)+": "+path.read_text(errors="replace")[-1800:])
    return path.read_text(errors="replace")

def ffmpeg():
    return ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
            "-threads", "2", "-filter_threads", "2", "-filter_complex_threads", "2"]

def decode_video(source, destination, roi, output_dir):
    x,y,w,h = roi
    fire, room = destination/"fire.gray", destination/"room.rgb"
    graph = ("[0:v]split=2[f][r];"
             f"[f]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},fps={FPS},scale=64:36,format=gray[fire];"
             "[r]fps=1/30,scale=320:180,format=rgb24[room]")
    run("decode-full-video", ffmpeg()+["-i",str(source),"-filter_complex",graph,
        "-map","[fire]","-an","-f","rawvideo","-pix_fmt","gray",str(fire),
        "-map","[room]","-an","-f","rawvideo","-pix_fmt","rgb24",str(room)],output_dir,1200)
    return np.fromfile(fire,dtype=np.uint8).reshape(-1,36,64), np.fromfile(room,dtype=np.uint8).reshape(-1,180,320,3)

def decode_audio(source, destination, output_dir):
    target = destination/"audio.f32"
    run("decode-full-audio", ffmpeg()+["-i",str(source),"-vn","-ac","1","-ar",str(RATE),
        "-f","f32le",str(target)],output_dir,300)
    return np.fromfile(target,dtype="<f4")

def review_room(frames, roi, directory, ident):
    chosen = np.unique(np.linspace(0,len(frames)-1,min(24,len(frames))).astype(int))
    sheet = Image.new("RGB",(4*320, int(np.ceil(len(chosen)/4))*204),(16,16,16))
    draw = ImageDraw.Draw(sheet)
    for pos,index in enumerate(chosen):
        x,y=(pos%4)*320,(pos//4)*204
        sheet.paste(Image.fromarray(frames[index]),(x,y))
        draw.text((x+5,y+183),f"~{index*30//60:03d}:{index*30%60:02d}",fill=(245,245,245))
    target = directory/(ident+"-whole-timeline.jpg")
    sheet.save(target,quality=88)
    gray = frames.astype(np.float32).mean(axis=3)
    motion = np.std(np.diff(gray,axis=0),axis=0)
    heat = np.clip(motion*8,0,255).astype(np.uint8)
    Image.fromarray(heat).save(directory/(ident+"-room-change-map.png"))
    x,y,w,h=roi
    outside = np.ones((180,320),bool)
    outside[int(y*180):int((y+h)*180),int(x*320):int((x+w)*320)] = False
    return {"contact_sheet":target.name,"room_samples":len(frames),"room_sample_step_seconds":30,
            "thumbnail_timestamp_uncertainty_seconds":15,
            "outside_fire_pixels_with_temporal_change_gt_1":float(np.mean(motion[outside]>1)),
            "interpretation":"A low value warrants manual still-composite review; it is not an AI verdict."}

def review_matches(result, source, output, ident):
    for track in ["video_analysis","audio_analysis"]:
        matches = result[track].get("matches",[])
        if not matches:
            continue
        match=matches[0]
        for position,label in [(match["first_start_seconds"],"a"),(match["second_start_seconds"],"b")]:
            run("review-match",ffmpeg()+["-ss",str(position),"-i",str(source),"-t","8",
                "-vf","scale=640:-2","-c:v","libx264","-preset","veryfast","-crf","24",
                "-threads","2","-c:a","aac","-b:a","96k","-ac","2",
                str(output/"review"/(ident+"-"+track+"-"+label+".mp4"))],output,60)

def validate_input_files(items, directory):
    paths = []
    directory = Path(directory).resolve()
    for item in items:
        path = directory/item["filename"]
        if path.resolve().parent != directory or path.is_symlink():
            raise ValueError("Input must be an owned regular file in the input directory")
        if path.stat().st_size != item["bytes"]:
            raise ValueError("Input byte length does not match the manifest")
        if sha256(path) != item["sha256"]:
            raise ValueError("Input SHA256 does not match the manifest")
        paths.append(path)
    return paths

def private_source(candidate, work, output):
    if INPUT_DIR is None:
        raise ValueError("Private input manifest requires --input-directory")
    video, audio = validate_input_files(candidate["input_files"], INPUT_DIR)
    source = work/"source.mkv"
    run("mux-input-copy-only",ffmpeg()+["-i",str(video),"-i",str(audio),
        "-map","0:v:0","-map","1:a:0","-c","copy",str(source)],output,120)
    return source, candidate["input_metadata"]

def obtain_source(candidate, work, output):
    if candidate.get("input_files"):
        return private_source(candidate, work, output)
    run("download-"+candidate["id"],[sys.executable,"-m","yt_dlp","--ignore-config","--no-playlist",
        "--socket-timeout","20","--retries","1","--fragment-retries","1","--concurrent-fragments","1",
        "--max-filesize","900M","--write-info-json","--no-progress","--js-runtimes","node",
        "-f","bv[height<=360][vcodec^=avc1]+ba[abr<=80]/bv[height<=360]+ba/b[height<=360]",
        "--merge-output-format","mkv","-o",str(work/"source.%(ext)s"),candidate["url"]],output,420)
    sources = [p for p in work.glob("source.*") if p.suffix in {".mkv",".mp4",".webm"}]
    if len(sources)!=1:
        raise RuntimeError("Expected exactly one complete downloaded source")
    return sources[0], json.loads((work/"source.info.json").read_text())

def has_short_repeat(result):
    return any(match["lag_seconds"] < MIN_REPEAT_SECONDS
               for match in result.get("matches",[]))

def analyze(candidate, output):
    ident = candidate["id"]
    work = output/"work"/ident
    work.mkdir(parents=True)
    result = {"id":ident,"url":candidate["url"],"status":"candidate",
              "approved_for_catalog":False,"provenance":candidate}
    try:
        source, metadata = obtain_source(candidate,work,output)
        probe = json.loads(run("probe-"+ident,["ffprobe","-v","error","-show_format","-show_streams",
                                               "-of","json",str(source)],output,30))
        duration = float(probe["format"]["duration"])
        if abs(duration-float(candidate["duration_seconds"]))>5:
            raise RuntimeError("Full-source duration does not match the inspected public recording")
        result["source"] = {"sha256":sha256(source),"bytes":source.stat().st_size,"duration_seconds":duration,
                            "formats":metadata.get("format_id"),"title":metadata.get("title"),
                            "uploader":metadata.get("uploader"),"channel_id":metadata.get("channel_id"),
                            "upload_date":metadata.get("upload_date"),"streams":probe["streams"]}
        frames, room = decode_video(source,work,candidate["fire_roi"],output)
        result["video_analysis"] = video_repeats(frames,FPS)
        result["room_review"] = review_room(room,candidate["fire_roi"],output/"review",ident)
        del frames, room
        sound = decode_audio(source,work,output)
        result["audio_analysis"] = audio_repeats(sound,RATE)
        del sound
        video = result["video_analysis"]
        audio = result["audio_analysis"]
        result["status"] = "rejected_short_repeat" if any(
            has_short_repeat(r) for r in [video,audio]) else "awaiting_manual_capture_and_room_review"
        if not all(abs(r.get("full_timeline_seconds",0)-duration)<5 for r in [video,audio]):
            result["status"] = "incomplete_analysis"
        review_matches(result, source, output, ident)
    except Exception as exc:
        result["status"]="blocked"
        result["error"]=str(exc)
    save(output/(ident+"-result.json"),result)
    print(json.dumps({"id":ident,"status":result["status"],"error":result.get("error","")[:500]}),flush=True)
    return result

def main():
    global DEADLINE, LOG_DIR, INPUT_DIR
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--input-directory",type=Path)
    args=parser.parse_args()
    INPUT_DIR=args.input_directory
    if os.environ.get("GITHUB_ACTIONS")!="true" or os.environ.get("RUNNER_ENVIRONMENT")!="github-hosted":
        raise SystemExit("Full-media analysis is restricted to genuine hosted GitHub CI")
    os.sched_setaffinity(0,sorted(os.sched_getaffinity(0))[:THREADS])
    DEADLINE=time.monotonic()+1500
    output=args.output
    output.mkdir(exist_ok=False)
    for name in ["work","review","logs"]:
        (output/name).mkdir()
    LOG_DIR=output/"logs"
    candidates=json.loads(args.manifest.read_text())["candidates"]
    if len(candidates)>2:
        raise SystemExit("At most two sources per bounded run")
    receipt={"created_at":datetime.now(timezone.utc).isoformat(),
             "sha":os.environ.get("GITHUB_SHA"),
             "analysis_source_sha":os.environ.get("ANALYSIS_SOURCE_SHA",os.environ.get("GITHUB_SHA")),"run_id":os.environ.get("GITHUB_RUN_ID"),
             "runner_environment":os.environ.get("RUNNER_ENVIRONMENT"),
             "script_sha256":sha256(__file__),"manifest_sha256":sha256(args.manifest),
             "limits":{"threads":2,"work_bytes":MAX_BYTES,"script_wall_seconds":1500},
             "automatically_approved":False,"results":[]}
    save(output/"receipt.json",receipt)
    for candidate in candidates:
        receipt["results"].append(analyze(candidate,output))
        save(output/"receipt.json",receipt)
    return int(any(r["status"]=="blocked" for r in receipt["results"]))

if __name__=="__main__":
    raise SystemExit(main())
