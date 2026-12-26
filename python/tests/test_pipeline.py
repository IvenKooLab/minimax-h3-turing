"""Unit tests for image upload, dry-run, and the resumable multi-shot JSONL chain.

Covers:
* /upload/image duplicate filename handling (subfolder + renamed name injection)
* refusal to upload/overwrite h3_default_firstframe.png
* CLI run --dry-run (verifies image, seed, output prefix without submitting)
* chain failure stops at the failing shot and records prompt_id / status / input_hash
* chain empty output stops at the failing shot
* chain resume skips completed shots (matching input_hash + intact output) and
  re-runs from the previously failed shot
* ffmpeg trim (120f) + concat (3x120 = 360f) + ffprobe verification (360f, 24fps, 15s)
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from h3turing.cli import main  # noqa: E402
from h3turing.client import ComfyUI, uploaded_image_ref  # noqa: E402
from h3turing.pipeline import (  # noqa: E402
    ChainError,
    concat_shots,
    extract_frame,
    run_chain,
    trim_shot,
    verify_merged_video,
)
from h3turing.workflows import load, set_image, set_output_prefix  # noqa: E402


def _make_tiny_png(path: Path, payload: bytes = b"PNGDATA") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + payload)
    return path


def _make_fake_mp4(path: Path, *, frames: int = 124, fps: int = 24, color: str = "blue") -> Path:
    """Generate a tiny real MP4 with synchronized audio using ffmpeg (when available)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dur = frames / float(fps)
    cmd = [
        "ffmpeg", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s=64x64:r={fps}:d={dur:.6f}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={dur:.6f}",
        "-frames:v", str(frames),
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        str(path),
    ]
    subprocess.run(cmd, check=True)
    return path


class _MockComfyState:
    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.uploads: dict[str, int] = {}
        self.submitted: list[tuple[str, dict]] = []
        self.behaviors: list[dict] = []  # popped per /prompt call
        self.histories: dict[str, dict] = {}
        self.counter = 0


def _start_mock_server(state: _MockComfyState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/system_stats":
                self._send_json(200, {"system": {"comfyui_version": "0.45.0"}})
            elif self.path == "/queue":
                self._send_json(200, {"queue_running": [], "queue_pending": []})
            elif self.path.startswith("/history/"):
                pid = self.path.split("/history/", 1)[1]
                entry = state.histories.get(pid)
                self._send_json(200, {pid: entry} if entry else {})
            else:
                self._send_json(404, {})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if self.path == "/upload/image":
                # Parse filename and subfolder from multipart body
                text = body.decode("latin1")
                filename = "upload.png"
                subfolder = ""
                if 'filename="' in text:
                    filename = text.split('filename="', 1)[1].split('"', 1)[0]
                if 'name="subfolder"\r\n\r\n' in text:
                    subfolder = text.split('name="subfolder"\r\n\r\n', 1)[1].split("\r\n", 1)[0]
                key = f"{subfolder}/{filename}"
                count = state.uploads.get(key, 0)
                state.uploads[key] = count + 1
                if count > 0:
                    stem, dot, ext = filename.rpartition(".")
                    ret_name = f"{stem} ({count}).{ext}" if dot else f"{filename} ({count})"
                else:
                    ret_name = filename
                self._send_json(200, {"name": ret_name, "subfolder": subfolder, "type": "input"})
                return

            if self.path == "/prompt":
                payload = json.loads(body.decode("utf-8"))
                state.counter += 1
                pid = f"pid-{state.counter}"
                state.submitted.append((pid, payload["prompt"]))
                beh = state.behaviors.pop(0) if state.behaviors else {"mode": "ok"}
                mode = beh.get("mode", "ok")
                if mode == "error":
                    state.histories[pid] = {
                        "status": {"status_str": "error", "completed": False, "messages": [["execution_error", {"node_id": "11"}]]},
                        "outputs": {},
                    }
                elif mode == "empty":
                    state.histories[pid] = {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {},
                    }
                else:
                    fname = beh.get("filename", f"shot_{state.counter}.mp4")
                    sub = beh.get("subfolder", "video")
                    out_file = state.output_dir / sub / fname
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    if beh.get("copy_from"):
                        shutil.copyfile(beh["copy_from"], out_file)
                    else:
                        out_file.write_bytes(b"FAKEVIDEO")
                    state.histories[pid] = {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {
                            "15": {
                                "videos": [{"filename": fname, "subfolder": sub, "type": "output"}]
                            }
                        },
                    }
                self._send_json(200, {"prompt_id": pid})
                return

            self._send_json(404, {})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class TestUploadAndDryRun(unittest.TestCase):
    def test_upload_duplicate_rename_and_inject(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state = _MockComfyState(tmp / "out")
            srv, base = _start_mock_server(state)
            try:
                img = _make_tiny_png(tmp / "ran.png")
                comfy = ComfyUI(base=base, retries=1, backoff=0.01)
                r1 = comfy.upload_image(img, subfolder="h3turing", overwrite=False)
                r2 = comfy.upload_image(img, subfolder="h3turing", overwrite=False)
                self.assertEqual(uploaded_image_ref(r1), "h3turing/ran.png")
                self.assertEqual(uploaded_image_ref(r2), "h3turing/ran (1).png")

                g = load("h3_w4a8_i2v_pdd8_t8_api")
                set_image(g, uploaded_image_ref(r2))
                set_output_prefix(g, "video/test_prefix")
                self.assertEqual(g["20"]["inputs"]["image"], "h3turing/ran (1).png")
                self.assertEqual(g["15"]["inputs"]["filename_prefix"], "video/test_prefix")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_refuses_protected_default_firstframe(self):
        with tempfile.TemporaryDirectory() as td:
            img = _make_tiny_png(Path(td) / "h3_default_firstframe.png")
            comfy = ComfyUI(base="http://127.0.0.1:9", retries=1, backoff=0.01)
            with self.assertRaises(ValueError):
                comfy.upload_image(img)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["run", "--tier", "i2v-ultra", "--image", str(img), "--dry-run"])
            self.assertEqual(rc, 1)

    def test_cli_run_dry_run_checks_image_seed_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            img = _make_tiny_png(Path(td) / "ran.png")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main([
                    "run", "--tier", "i2v-ultra",
                    "--image", str(img),
                    "--seed", "170",
                    "--prefix", "video/ran_check",
                    "--dry-run",
                ])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["images"], ["h3turing/ran.png"])
            self.assertEqual(data["seeds"], [170])
            self.assertEqual(data["prefixes"], ["video/ran_check"])


class TestChainPipeline(unittest.TestCase):
    def test_resume_uses_workflow_content_at_the_same_path(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            image = _make_tiny_png(tmp / "start.png")
            wf = tmp / "workflow.json"
            manifest = tmp / "shots.jsonl"
            manifest.write_text(json.dumps({"id": "s0", "prompt": "test", "image": str(image),
                                            "workflow": str(wf)}), encoding="utf-8")
            state = _MockComfyState(tmp / "out")
            srv, base = _start_mock_server(state)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            comfy = ComfyUI(base=base, retries=1)
            comfy.wait = lambda pid, max_s=1800.0: _fast_wait(comfy, pid)

            def render(graph, **formatting):
                wf.write_text(json.dumps(graph, **formatting), encoding="utf-8")
                return run_chain(manifest, comfy, comfy_output_dir=state.output_dir,
                                 work_dir=tmp / "work", merge=False)["shots"]["s0"]["prompt_id"]

            graph = load("h3_w4a8_i2v_compat_api")
            original = render(graph)
            self.assertEqual(render(graph, indent=2, sort_keys=True), original)
            self.assertNotEqual(render(load("h3_w4a8_i2v_t8draft_api")), original)
            self.assertEqual(len(state.submitted), 2)
            wf.write_text("broken", encoding="utf-8")
            with self.assertRaises(ChainError):
                run_chain(manifest, comfy, comfy_output_dir=state.output_dir,
                          work_dir=tmp / "work", merge=False)
            ledger = json.loads((tmp / "work" / "chain_state.json").read_text(encoding="utf-8"))
            self.assertEqual(ledger["shots"]["s0"]["status"], "failed")

    def test_failure_stops_at_current_shot_and_resumes(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            comfy_out = tmp / "comfy_out"
            work = tmp / "work"
            img0 = _make_tiny_png(tmp / "shot0.png", b"IMG0")
            img1 = _make_tiny_png(tmp / "shot1.png", b"IMG1")
            img2 = _make_tiny_png(tmp / "shot2.png", b"IMG2")
            manifest = tmp / "shots.jsonl"
            manifest.write_text("\n".join([
                json.dumps({"id": "s0", "prompt": "p0", "seed": 170, "image": str(img0)}),
                json.dumps({"id": "s1", "prompt": "p1", "seed": 171, "image": str(img1)}),
                json.dumps({"id": "s2", "prompt": "p2", "seed": 172, "image": str(img2)}),
            ]), encoding="utf-8")

            state = _MockComfyState(comfy_out)
            # First attempt: s0 succeeds, s1 fails -> must NOT submit s2
            state.behaviors = [{"mode": "ok", "filename": "s0.mp4"}, {"mode": "error"}]
            srv, base = _start_mock_server(state)
            try:
                comfy = ComfyUI(base=base, retries=1, backoff=0.01)
                comfy.wait = lambda pid, max_s=1800.0: _fast_wait(comfy, pid)

                with self.assertRaises(ChainError) as cm:
                    run_chain(manifest, comfy, comfy_output_dir=comfy_out, work_dir=work,
                              default_tier="i2v-ultra", merge=False)
                self.assertEqual(cm.exception.shot_id, "s1")
                self.assertEqual(len(state.submitted), 2)

                ledger = json.loads((work / "chain_state.json").read_text(encoding="utf-8"))
                self.assertEqual(ledger["shots"]["s0"]["status"], "completed")
                self.assertEqual(ledger["shots"]["s0"]["prompt_id"], "pid-1")
                self.assertTrue(ledger["shots"]["s0"]["input_hash"])
                self.assertEqual(ledger["shots"]["s1"]["status"], "failed")
                self.assertEqual(ledger["shots"]["s1"]["prompt_id"], "pid-2")
                self.assertNotIn("s2", ledger["shots"])

                # Resume: s0 must be skipped, only s1 and s2 submitted
                state.behaviors = [
                    {"mode": "ok", "filename": "s1.mp4"},
                    {"mode": "ok", "filename": "s2.mp4"},
                ]
                final_state = run_chain(manifest, comfy, comfy_output_dir=comfy_out, work_dir=work,
                                        default_tier="i2v-ultra", merge=False)
                self.assertEqual(len(state.submitted), 4)  # 2 initial + 2 resumed (s0 skipped)
                for sid in ("s0", "s1", "s2"):
                    self.assertEqual(final_state["shots"][sid]["status"], "completed")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_empty_output_stops_at_current_shot(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            img0 = _make_tiny_png(tmp / "shot0.png")
            img1 = _make_tiny_png(tmp / "shot1.png")
            manifest = tmp / "shots.jsonl"
            manifest.write_text("\n".join([
                json.dumps({"id": "s0", "prompt": "p0", "seed": 170, "image": str(img0)}),
                json.dumps({"id": "s1", "prompt": "p1", "seed": 171, "image": str(img1)}),
            ]), encoding="utf-8")

            state = _MockComfyState(tmp / "out")
            state.behaviors = [{"mode": "empty"}]
            srv, base = _start_mock_server(state)
            try:
                comfy = ComfyUI(base=base, retries=1, backoff=0.01)
                comfy.wait = lambda pid, max_s=1800.0: _fast_wait(comfy, pid)
                with self.assertRaises(ChainError) as cm:
                    run_chain(manifest, comfy, comfy_output_dir=tmp / "out", work_dir=tmp / "work",
                              default_tier="i2v-ultra", merge=False)
                self.assertEqual(cm.exception.shot_id, "s0")
                self.assertIn("empty outputs", str(cm.exception))
                self.assertEqual(len(state.submitted), 1)
            finally:
                srv.shutdown()
                srv.server_close()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_three_shot_relay_trim_concat_and_ffprobe(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src0 = _make_fake_mp4(tmp / "src0.mp4", frames=124, fps=24, color="red")
            src1 = _make_fake_mp4(tmp / "src1.mp4", frames=124, fps=24, color="green")
            src2 = _make_fake_mp4(tmp / "src2.mp4", frames=124, fps=24, color="blue")
            img0 = _make_tiny_png(tmp / "ran.png")

            manifest = tmp / "three.jsonl"
            # Shot 0 has explicit image; shots 1 and 2 relay frame 119 from previous shot
            manifest.write_text("\n".join([
                json.dumps({"id": "shot0", "prompt": "p0", "seed": 170, "image": str(img0)}),
                json.dumps({"id": "shot1", "prompt": "p1", "seed": 171}),
                json.dumps({"id": "shot2", "prompt": "p2", "seed": 172}),
            ]), encoding="utf-8")

            state = _MockComfyState(tmp / "out")
            state.behaviors = [
                {"mode": "ok", "filename": "shot0.mp4", "copy_from": str(src0)},
                {"mode": "ok", "filename": "shot1.mp4", "copy_from": str(src1)},
                {"mode": "ok", "filename": "shot2.mp4", "copy_from": str(src2)},
            ]
            srv, base = _start_mock_server(state)
            try:
                comfy = ComfyUI(base=base, retries=1, backoff=0.01)
                comfy.wait = lambda pid, max_s=1800.0: _fast_wait(comfy, pid)
                res = run_chain(
                    manifest, comfy,
                    comfy_output_dir=tmp / "out",
                    work_dir=tmp / "work",
                    default_tier="i2v-ultra",
                    trim_frames=120,
                    fps=24.0,
                    merge=True,
                    require_audio=True,
                )
                merged = res["merged"]
                self.assertEqual(merged["nb_frames"], 360)
                self.assertAlmostEqual(merged["fps"], 24.0, places=2)
                self.assertAlmostEqual(merged["duration_s"], 15.0, delta=0.15)
                self.assertTrue(merged["has_audio"])
                self.assertTrue((tmp / "work" / "relay_frames" / "shot1_from_prev_f119.png").is_file())
                self.assertTrue((tmp / "work" / "relay_frames" / "shot2_from_prev_f119.png").is_file())
            finally:
                srv.shutdown()
                srv.server_close()


def _fast_wait(comfy: ComfyUI, pid: str) -> dict:
    h = comfy.history(pid)
    assert h is not None
    st = h.get("status", {})
    if st.get("status_str") == "error":
        raise RuntimeError(f"execution error: {json.dumps(st)}")
    return h


class TestExperimentalWorkflows(unittest.TestCase):
    def test_pih3_workflows_clean_and_valid(self):
        wf_dir = Path(__file__).resolve().parents[2] / "workflows"
        files = sorted(wf_dir.glob("h3_pih3_*.json"))
        self.assertGreaterEqual(len(files), 3)
        banned = ["d:/tools", "e:/work", "c:/users", "fangu", "112.74."]
        for p in files:
            g = json.loads(p.read_text(encoding="utf-8"))
            raw = json.dumps(g).lower()
            for b in banned:
                self.assertNotIn(b, raw, f"{p.name} leaks {b!r}")
            self.assertIn("__H3_PROMPT__", json.dumps(g), p.name)
            load_imgs = [n["inputs"]["image"] for n in g.values() if n.get("class_type") == "LoadImage"]
            self.assertEqual(load_imgs, ["h3_default_firstframe.png"], p.name)
            scheds = [n["inputs"] for n in g.values() if n.get("class_type") == "pi-Flow Scheduler"]
            self.assertEqual(len(scheds), 1, p.name)
            self.assertEqual(scheds[0]["steps"], 2)
            self.assertEqual(scheds[0]["max_raw_t"], 1.0)
            self.assertEqual(scheds[0]["final_step_size_scale"], 0.5)


if __name__ == "__main__":
    unittest.main()
