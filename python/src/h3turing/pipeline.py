"""Multi-shot JSONL chain runner with relay-frame extraction, resume, and ffprobe verification.

Designed for sequential MiniMax H3 I2V shots:
* Shot 0 references an explicit first-frame image; subsequent shots default to
  extracting 0-indexed frame 119 from the previous shot's output video (or an
  explicit per-shot ``image`` / ``relay_frame`` override).
* Each shot records ``prompt_id``, ``status``, ``input_hash``, uploaded image
  reference, and output path in a persistent ledger (``chain_state.json``).
* Resumable: completed shots whose ``input_hash`` and output file still match
  are skipped; any upload/execution/empty-output failure stops immediately at
  the failing shot.
* Merges the first ``trim_frames`` (default 120) of each shot with synchronized
  audio trimming and verifies final frame count, fps, and duration via ffprobe.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .client import ComfyUI, extract_outputs, uploaded_image_ref
from .tiers import get as get_tier
from .workflows import (
    load as load_workflow,
    set_image,
    set_output_prefix,
    set_prompt,
    set_seed,
    set_video_size,
)


class ChainError(RuntimeError):
    """Raised when a shot fails; stops the chain at the current shot."""

    def __init__(self, shot_id: str, message: str, *, prompt_id: str | None = None):
        self.shot_id = shot_id
        self.prompt_id = prompt_id
        super().__init__(f"shot {shot_id!r} failed: {message}")


@dataclass
class ShotSpec:
    id: str
    prompt: str
    seed: int
    image: str | None = None
    relay_frame: int = 119
    prefix: str | None = None
    tier: str | None = None
    workflow: str | None = None
    width: int | None = None
    height: int | None = None
    length: int | None = None
    image_subfolder: str = "h3turing/chain"


def load_jsonl(path: str | Path) -> list[ShotSpec]:
    """Parse a JSONL shot manifest into a list of :class:`ShotSpec`."""
    p = Path(path)
    specs: list[ShotSpec] = []
    seen: set[str] = set()
    for idx, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError(f"{p}:{idx}: expected JSON object")
        shot_id = str(obj.get("id") or f"shot{len(specs)}")
        if shot_id in seen:
            raise ValueError(f"{p}:{idx}: duplicate shot id {shot_id!r}")
        seen.add(shot_id)
        if not obj.get("prompt"):
            raise ValueError(f"{p}:{idx}: shot {shot_id!r} missing required 'prompt'")
        specs.append(ShotSpec(
            id=shot_id,
            prompt=str(obj["prompt"]),
            seed=int(obj.get("seed", 170 + len(specs))),
            image=str(obj["image"]) if obj.get("image") else None,
            relay_frame=int(obj.get("relay_frame", 119)),
            prefix=str(obj["prefix"]) if obj.get("prefix") else None,
            tier=str(obj["tier"]) if obj.get("tier") else None,
            workflow=str(obj["workflow"]) if obj.get("workflow") else None,
            width=int(obj["width"]) if obj.get("width") is not None else None,
            height=int(obj["height"]) if obj.get("height") is not None else None,
            length=int(obj["length"]) if obj.get("length") is not None else None,
            image_subfolder=str(obj.get("image_subfolder") or "h3turing/chain"),
        ))
    if not specs:
        raise ValueError(f"{p}: no shots found")
    return specs


def compute_input_hash(spec: ShotSpec, workflow_source: str, image_path: Path, *,
                       graph: dict[str, Any] | None = None) -> str:
    """Hash shot inputs, the parsed workflow and the exact first-frame bytes.

    Older ledgers recorded only the workflow name, so they require one rerun.
    JSON indentation and key order do not affect the result.
    """
    h = hashlib.sha256()
    meta = {
        "id": spec.id,
        "prompt": spec.prompt,
        "seed": spec.seed,
        "workflow": workflow_source,
        "graph": graph if graph is not None else load_workflow(workflow_source),
        "prefix": spec.prefix or f"video/chain_{spec.id}_s{spec.seed}",
        "width": spec.width,
        "height": spec.height,
        "length": spec.length,
        "relay_frame": spec.relay_frame,
        "image_sha256": hashlib.sha256(image_path.read_bytes()).hexdigest(),
    }
    h.update(json.dumps(meta, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()


def extract_frame(video_path: str | Path, frame_index: int, out_image: str | Path,
                  *, ffmpeg: str = "ffmpeg") -> Path:
    """Extract a single 0-indexed video frame via ffmpeg."""
    src = Path(video_path)
    dst = Path(out_image)
    if not src.is_file():
        raise FileNotFoundError(f"cannot extract frame from missing video: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-loglevel", "error", "-y",
        "-i", str(src),
        "-vf", f"select=eq(n\\,{int(frame_index)})",
        "-vsync", "vfr",
        "-frames:v", "1",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(
            f"ffmpeg frame extraction failed (frame {frame_index} from {src}): "
            f"rc={proc.returncode} stderr={proc.stderr.strip()}"
        )
    return dst


def trim_shot(video_path: str | Path, out_path: str | Path, *,
              frames: int = 120, fps: float = 24.0, ffmpeg: str = "ffmpeg") -> Path:
    """Trim a shot to the first ``frames`` video frames with synchronized audio."""
    src = Path(video_path)
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dur_s = frames / fps
    has_audio = _has_audio_stream(src)
    cmd = [ffmpeg, "-loglevel", "error", "-y", "-i", str(src)]
    if has_audio:
        cmd += [
            "-vf", f"trim=start_frame=0:end_frame={int(frames)},setpts=PTS-STARTPTS,fps={fps:g}",
            "-af", f"atrim=start=0:end={dur_s:.6f},asetpts=PTS-STARTPTS",
            "-frames:v", str(int(frames)),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
            "-c:a", "aac", "-ar", "48000", "-ac", "2",
            str(dst),
        ]
    else:
        cmd += [
            "-vf", f"trim=start_frame=0:end_frame={int(frames)},setpts=PTS-STARTPTS,fps={fps:g}",
            "-frames:v", str(int(frames)),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
            "-an",
            str(dst),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg trim failed for {src}: rc={proc.returncode} stderr={proc.stderr.strip()}")
    return dst


def concat_shots(trimmed_paths: list[Path], merged_path: str | Path, *,
                 fps: float = 24.0, total_frames: int | None = None,
                 ffmpeg: str = "ffmpeg") -> Path:
    """Concatenate trimmed clips with synced audio using ffmpeg's concat filter."""
    if not trimmed_paths:
        raise ValueError("no clips to concatenate")
    dst = Path(merged_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    all_audio = all(_has_audio_stream(p) for p in trimmed_paths)
    cmd = [ffmpeg, "-loglevel", "error", "-y"]
    for p in trimmed_paths:
        cmd += ["-i", str(p)]
    n = len(trimmed_paths)
    dur_args: list[str] = []
    if total_frames is not None:
        dur_args = ["-frames:v", str(int(total_frames)), "-t", f"{total_frames / fps:.6f}"]
    if all_audio:
        inputs = "".join(f"[{i}:v][{i}:a]" for i in range(n))
        filt = f"{inputs}concat=n={n}:v=1:a=1[v][a]"
        cmd += [
            "-filter_complex", filt,
            "-map", "[v]", "-map", "[a]",
            "-r", f"{fps:g}",
            *dur_args,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
            "-c:a", "aac", "-ar", "48000", "-ac", "2",
            str(dst),
        ]
    else:
        inputs = "".join(f"[{i}:v]" for i in range(n))
        filt = f"{inputs}concat=n={n}:v=1:a=0[v]"
        cmd += [
            "-filter_complex", filt,
            "-map", "[v]",
            "-r", f"{fps:g}",
            *dur_args,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
            "-an",
            str(dst),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg concat failed: rc={proc.returncode} stderr={proc.stderr.strip()}")
    return dst


def _parse_rate(rate_str: str) -> float:
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        return float(num) / float(den) if float(den) else 0.0
    return float(rate_str)


def probe_video(video_path: str | Path, *, ffprobe: str = "ffprobe") -> dict[str, Any]:
    """Run ffprobe and return parsed video/audio stream metadata."""
    p = Path(video_path)
    if not p.is_file():
        raise FileNotFoundError(f"video not found: {p}")
    cmd = [
        ffprobe, "-v", "error",
        "-count_frames",
        "-show_streams", "-show_format",
        "-of", "json",
        str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {p}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    vstream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    astream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if vstream is None:
        raise RuntimeError(f"no video stream in {p}")
    nb_frames_raw = vstream.get("nb_read_frames") or vstream.get("nb_frames")
    nb_frames = int(nb_frames_raw) if nb_frames_raw and str(nb_frames_raw).isdigit() else 0
    fps = _parse_rate(vstream.get("r_frame_rate") or vstream.get("avg_frame_rate") or "0/1")
    duration = float(data.get("format", {}).get("duration") or vstream.get("duration") or 0.0)
    return {
        "path": str(p),
        "width": int(vstream.get("width", 0)),
        "height": int(vstream.get("height", 0)),
        "nb_frames": nb_frames,
        "fps": fps,
        "duration_s": duration,
        "has_audio": astream is not None,
        "audio_codec": astream.get("codec_name") if astream else None,
        "audio_duration_s": float(astream.get("duration") or 0.0) if astream else 0.0,
    }


def _has_audio_stream(video_path: Path, *, ffprobe: str = "ffprobe") -> bool:
    try:
        info = probe_video(video_path, ffprobe=ffprobe)
        return bool(info["has_audio"])
    except Exception:
        return False


def verify_merged_video(video_path: str | Path, *, expected_frames: int = 360,
                        expected_fps: float = 24.0, expected_duration_s: float = 15.0,
                        duration_tol_s: float = 0.15, require_audio: bool = True,
                        ffprobe: str = "ffprobe") -> dict[str, Any]:
    """Verify frame count, fps, duration, and audio presence via ffprobe."""
    info = probe_video(video_path, ffprobe=ffprobe)
    errors: list[str] = []
    if info["nb_frames"] != expected_frames:
        errors.append(f"nb_frames={info['nb_frames']} (expected {expected_frames})")
    if abs(info["fps"] - expected_fps) > 0.05:
        errors.append(f"fps={info['fps']:.3f} (expected {expected_fps})")
    if abs(info["duration_s"] - expected_duration_s) > duration_tol_s:
        errors.append(f"duration={info['duration_s']:.3f}s (expected {expected_duration_s}±{duration_tol_s}s)")
    if require_audio and not info["has_audio"]:
        errors.append("missing audio stream")
    if errors:
        raise RuntimeError(f"merged video verification failed ({video_path}): " + "; ".join(errors))
    return info


def _load_state(state_path: Path) -> dict[str, Any]:
    if state_path.is_file():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"shots": {}, "merged": None}


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_path)


def _resolve_comfy_output(item: dict[str, Any], comfy_output_dir: Path) -> Path:
    sub = (item.get("subfolder") or "").strip().strip("/\\")
    if sub:
        return comfy_output_dir / sub / item["filename"]
    return comfy_output_dir / item["filename"]


def _resolve_workflow_source(spec: ShotSpec, default_tier: str | None,
                             default_workflow: str | None) -> str:
    if spec.workflow:
        return spec.workflow
    if spec.tier:
        return get_tier(spec.tier).workflow
    if default_workflow:
        return default_workflow
    if default_tier:
        return get_tier(default_tier).workflow
    raise ValueError(f"shot {spec.id!r}: must configure --tier or --workflow")


def run_chain(
    jsonl_path: str | Path,
    comfy: ComfyUI,
    *,
    comfy_output_dir: str | Path,
    work_dir: str | Path,
    default_tier: str | None = None,
    default_workflow: str | None = None,
    trim_frames: int = 120,
    fps: float = 24.0,
    max_s: float = 1800.0,
    merge: bool = True,
    require_audio: bool = True,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> dict[str, Any]:
    """Execute a resumable multi-shot chain from a JSONL manifest.

    Stops immediately at the first failing shot (upload failure, execution
    error, or empty/missing output) after recording its state in
    ``<work_dir>/chain_state.json``.
    """
    manifest = Path(jsonl_path)
    specs = load_jsonl(manifest)
    out_root = Path(comfy_output_dir)
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    state_path = work / "chain_state.json"
    state = _load_state(state_path)
    shots_state: dict[str, dict[str, Any]] = state.setdefault("shots", {})

    prev_output_video: Path | None = None
    trimmed_clips: list[Path] = []

    for idx, spec in enumerate(specs):
        wf_source = _resolve_workflow_source(spec, default_tier, default_workflow)
        entry = shots_state.get(spec.id, {})

        # Resolve first-frame image: explicit path, or extract frame 119 from previous shot
        if spec.image:
            img_path = Path(spec.image)
            if not img_path.is_absolute():
                img_path = (manifest.parent / img_path).resolve()
            if not img_path.is_file():
                entry.update({
                    "id": spec.id,
                    "index": idx,
                    "status": "failed",
                    "prompt_id": None,
                    "error": f"first-frame image not found: {img_path}",
                    "updated_at": time.time(),
                })
                shots_state[spec.id] = entry
                _save_state(state_path, state)
                raise ChainError(spec.id, f"first-frame image not found: {img_path}")
        else:
            if prev_output_video is None:
                entry.update({
                    "id": spec.id,
                    "index": idx,
                    "status": "failed",
                    "prompt_id": None,
                    "error": "first shot must specify an explicit 'image'",
                    "updated_at": time.time(),
                })
                shots_state[spec.id] = entry
                _save_state(state_path, state)
                raise ChainError(spec.id, "first shot must specify an explicit 'image'")
            relay_png = work / "relay_frames" / f"{spec.id}_from_prev_f{spec.relay_frame}.png"
            try:
                img_path = extract_frame(prev_output_video, spec.relay_frame, relay_png, ffmpeg=ffmpeg)
            except Exception as e:
                entry.update({
                    "id": spec.id,
                    "index": idx,
                    "status": "failed",
                    "prompt_id": None,
                    "error": str(e),
                    "updated_at": time.time(),
                })
                shots_state[spec.id] = entry
                _save_state(state_path, state)
                raise ChainError(spec.id, str(e)) from e

        # Submit the same graph we checked, even if the file changes during upload.
        try:
            graph = load_workflow(wf_source)
            input_hash = compute_input_hash(spec, wf_source, img_path, graph=graph)
        except (OSError, ValueError) as e:
            shots_state[spec.id] = {
                "id": spec.id, "index": idx, "status": "failed", "prompt_id": None,
                "error": str(e), "updated_at": time.time(),
            }
            _save_state(state_path, state)
            raise ChainError(spec.id, str(e)) from e

        # Resume check: skip if already completed with matching input hash & intact output file
        existing_out = Path(entry["output_path"]) if entry.get("output_path") else None
        if (
            entry.get("status") == "completed"
            and entry.get("input_hash") == input_hash
            and existing_out is not None
            and existing_out.is_file()
            and existing_out.stat().st_size > 0
        ):
            print(f"[chain] skip completed {spec.id} (hash={input_hash[:10]}, out={existing_out})", flush=True)
            prev_output_video = existing_out
            continue

        # Prepare graph and upload first frame
        entry = {
            "id": spec.id,
            "index": idx,
            "status": "running",
            "prompt_id": None,
            "input_hash": input_hash,
            "image_local": str(img_path),
            "image_ref": None,
            "outputs": [],
            "output_path": None,
            "error": None,
            "updated_at": time.time(),
        }
        shots_state[spec.id] = entry
        _save_state(state_path, state)

        pid: str | None = None
        t0 = time.time()
        try:
            upload_resp = comfy.upload_image(img_path, subfolder=spec.image_subfolder, overwrite=False)
            image_ref = uploaded_image_ref(upload_resp)
            entry["image_ref"] = image_ref

            set_prompt(graph, spec.prompt)
            set_seed(graph, spec.seed)
            set_image(graph, image_ref)
            prefix = spec.prefix or f"video/chain_{spec.id}_s{spec.seed}"
            set_output_prefix(graph, prefix)
            if spec.width is not None or spec.height is not None or spec.length is not None:
                set_video_size(graph, width=spec.width, height=spec.height, length=spec.length)

            pid = comfy.submit(graph, client_id=f"h3turing-chain-{spec.id}")
            entry["prompt_id"] = pid
            _save_state(state_path, state)

            history = comfy.wait(pid, max_s=max_s)
            items = extract_outputs(history)
            if not items:
                raise RuntimeError("ComfyUI returned empty outputs for completed job")

            # Prefer video/gif output over stray preview images
            media = next((it for it in items if it["kind"] in ("videos", "gifs")), items[0])
            out_file = _resolve_comfy_output(media, out_root)
            if not out_file.is_file() or out_file.stat().st_size == 0:
                raise RuntimeError(f"output file missing or empty: {out_file}")

            entry.update({
                "status": "completed",
                "outputs": items,
                "output_path": str(out_file),
                "wall_s": round(time.time() - t0, 2),
                "error": None,
                "updated_at": time.time(),
            })
            shots_state[spec.id] = entry
            _save_state(state_path, state)
            prev_output_video = out_file
            print(f"[chain] completed {spec.id} in {entry['wall_s']}s -> {out_file}", flush=True)
        except Exception as e:
            entry.update({
                "status": "failed",
                "prompt_id": pid,
                "wall_s": round(time.time() - t0, 2),
                "error": str(e),
                "updated_at": time.time(),
            })
            shots_state[spec.id] = entry
            _save_state(state_path, state)
            raise ChainError(spec.id, str(e), prompt_id=pid) from e

    if merge:
        trimmed_dir = work / "trimmed"
        for spec in specs:
            src_video = Path(shots_state[spec.id]["output_path"])
            trimmed = trimmed_dir / f"{spec.id}_{trim_frames}f.mp4"
            trim_shot(src_video, trimmed, frames=trim_frames, fps=fps, ffmpeg=ffmpeg)
            shots_state[spec.id]["trimmed_path"] = str(trimmed)
            trimmed_clips.append(trimmed)

        expected_frames = len(specs) * trim_frames
        expected_duration = expected_frames / fps
        merged_path = work / f"merged_{len(specs)}shots_{expected_frames}f.mp4"
        concat_shots(trimmed_clips, merged_path, fps=fps, total_frames=expected_frames, ffmpeg=ffmpeg)
        probe = verify_merged_video(
            merged_path,
            expected_frames=expected_frames,
            expected_fps=fps,
            expected_duration_s=expected_duration,
            require_audio=require_audio,
            ffprobe=ffprobe,
        )
        state["merged"] = probe
        _save_state(state_path, state)
        print(
            f"[chain] merged -> {merged_path} "
            f"({probe['width']}x{probe['height']}, {probe['nb_frames']}f, {probe['fps']}fps, {probe['duration_s']:.3f}s)",
            flush=True,
        )

    return state
