"""ComfyUI HTTP client with the operational discipline this handbook learned
the hard way:

* every request retries with backoff (ComfyUI's HTTP API lags or drops while
  the GPU is at 100% - a bare urlopen is how monitoring scripts die);
* 400 validation errors from v3-API nodes are parsed and surfaced with the
  actual missing-input list (they need EVERY parameter explicitly);
* same-seed re-submissions are silently deduplicated by ComfyUI's
  deterministic prompt_id - use :func:`bump_seed` when you truly want a
  re-render;
* polling includes stall detection (idle auto-exit and queue loss happen).
"""

from __future__ import annotations

import json
import mimetypes
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

PROTECTED_DEFAULT_IMAGE = "h3_default_firstframe.png"


def uploaded_image_ref(resp: dict[str, Any]) -> str:
    """Format ComfyUI /upload/image response into LoadImage's ``image`` input."""
    name = (resp.get("name") or "").strip()
    if not name:
        raise RuntimeError(f"ComfyUI /upload/image returned no filename: {resp!r}")
    subfolder = (resp.get("subfolder") or "").strip().strip("/\\")
    if subfolder:
        subfolder = subfolder.replace("\\", "/")
        return f"{subfolder}/{name}"
    return name


def extract_outputs(history: dict[str, Any]) -> list[dict[str, Any]]:
    """Return output media items (filename, subfolder, type, node_id, kind) from a history entry."""
    items: list[dict[str, Any]] = []
    for node_id, node_out in (history.get("outputs") or {}).items():
        if not isinstance(node_out, dict):
            continue
        for kind in ("videos", "gifs", "images"):
            for entry in node_out.get(kind, []) or []:
                if isinstance(entry, dict) and entry.get("filename"):
                    items.append({
                        "node_id": str(node_id),
                        "kind": kind,
                        "filename": entry["filename"],
                        "subfolder": entry.get("subfolder", ""),
                        "type": entry.get("type", "output"),
                    })
    return items


def _encode_multipart(fields: dict[str, str], file_field: str,
                      filename: str, content: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = f"----h3turing{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for key, val in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        + content
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def bump_seed(graph: dict[str, Any], delta: int = 1) -> dict[str, Any]:
    """Bump every noise_seed in the graph by ``delta`` (in place).

    Use after a crash/timeout when you want a *different* render: ComfyUI
    generates prompt_id deterministically from the input, so an unchanged
    graph is silently deduplicated. Note: on cache-accelerated tiers the
    re-render differs anyway (trajectory fork) - see the handbook FAQ #12.
    """
    for node in graph.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if inputs and "noise_seed" in inputs:
            inputs["noise_seed"] = int(inputs["noise_seed"]) + delta
    return graph


class ValidationError(RuntimeError):
    """ComfyUI rejected the graph; ``missing`` lists the offending inputs.

    Note: a 400 here is *loud* - the more dangerous failure is the silent one
    (handbook docs/09): quantized weights + LoRA deltas that never apply while
    rendering continues normally. Always check the server log for
    'ERROR lora' lines after installing new pip packages or new LoRAs.
    """

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        self.missing: list[tuple[str, str]] = []
        for nid, errs in (payload.get("node_errors") or {}).items():
            for e in errs.get("errors", []):
                if e.get("type") == "required_input_missing":
                    self.missing.append((nid, e.get("details") or e.get("message", "")))
        hint = ""
        if self.missing:
            hint = " (v3-API nodes need every input passed explicitly - see the handbook FAQ #11)"
        detail = "; ".join(f"node {n}: {d}" for n, d in self.missing)
        super().__init__(f"ComfyUI validation failed: {payload.get('error')}{hint} {detail}".strip())


class ComfyUI:
    def __init__(self, base: str = "http://127.0.0.1:8188",
                 timeout: float = 90.0, retries: int = 3, backoff: float = 5.0):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff

    # -- low level ---------------------------------------------------------
    def _call(self, path: str, payload: dict | None = None, method: str | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(
                    self.base + path, data=data, method=method,
                    headers={"Content-Type": "application/json"})
                return json.loads(urllib.request.urlopen(req, timeout=self.timeout).read())
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    try:
                        raise ValidationError(json.loads(e.read().decode()))
                    except json.JSONDecodeError:
                        raise ValidationError({"error": {"message": e.read()[:400]}})
                last = e
            except Exception as e:  # timeout / conn refused while GPU is busy
                last = e
            time.sleep(self.backoff * (attempt + 1))
        raise RuntimeError(f"ComfyUI {self.base}{path} failed after {self.retries} attempts: {last}")

    # -- high level --------------------------------------------------------
    def alive(self) -> bool:
        try:
            self._call("/system_stats")
            return True
        except Exception:
            return False

    def queue(self) -> dict[str, list]:
        q = self._call("/queue")
        return {"running": q.get("queue_running", []),
                "pending": q.get("queue_pending", [])}

    def clear_queue(self) -> None:
        self._call("/queue", {"clear": True})

    def interrupt(self) -> None:
        self._call("/interrupt", {})

    def upload_image(self, image_path: str | Path, *, subfolder: str = "h3turing",
                     overwrite: bool = False, image_type: str = "input",
                     filename: str | None = None) -> dict[str, Any]:
        """Upload a local image to ComfyUI ``/upload/image``.

        Refuses to target ``h3_default_firstframe.png`` so the bundled fallback
        image is never overwritten. Returns the parsed JSON dict containing
        ``name``, ``subfolder`` and ``type``.
        """
        path = Path(image_path)
        if not path.is_file():
            raise FileNotFoundError(f"image not found: {path}")
        target_name = Path(filename or path.name).name
        if target_name.lower() == PROTECTED_DEFAULT_IMAGE:
            raise ValueError(
                f"refusing to upload or overwrite protected default image: {PROTECTED_DEFAULT_IMAGE}"
            )
        content = path.read_bytes()
        ctype = mimetypes.guess_type(target_name)[0] or "application/octet-stream"
        fields = {
            "type": image_type,
            "overwrite": "true" if overwrite else "false",
        }
        clean_sub = (subfolder or "").strip().strip("/\\").replace("\\", "/")
        if clean_sub:
            fields["subfolder"] = clean_sub
        body, header_ct = _encode_multipart(fields, "image", target_name, content, ctype)

        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(
                    self.base + "/upload/image",
                    data=body,
                    method="POST",
                    headers={"Content-Type": header_ct},
                )
                resp = json.loads(urllib.request.urlopen(req, timeout=self.timeout).read())
                if not isinstance(resp, dict) or not resp.get("name"):
                    raise RuntimeError(f"unexpected /upload/image response: {resp!r}")
                return resp
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    raise RuntimeError(f"ComfyUI /upload/image rejected upload (HTTP 400): {e.read()[:400]!r}")
                last = e
            except Exception as e:
                last = e
            time.sleep(self.backoff * (attempt + 1))
        raise RuntimeError(f"ComfyUI {self.base}/upload/image failed after {self.retries} attempts: {last}")

    def submit(self, graph: dict[str, Any], client_id: str = "h3turing") -> str:
        """Submit an API graph; returns prompt_id. Raises ValidationError on 400."""
        resp = self._call("/prompt", {"prompt": graph, "client_id": client_id})
        if "prompt_id" not in resp:  # defensive: some builds inline errors
            raise ValidationError(resp)
        return resp["prompt_id"]

    def history(self, prompt_id: str) -> dict[str, Any] | None:
        return self._call(f"/history/{prompt_id}").get(prompt_id)

    def wait(self, prompt_id: str, max_s: float = 1800.0,
             poll_every: float = 10.0, stall_polls: int = 5) -> dict[str, Any]:
        """Poll until the job completes. Returns the history entry.

        Raises RuntimeError on execution error, on losing the job from the
        queue without history (stall), or on ``max_s`` timeout.
        """
        t0 = time.time()
        stalled = 0
        while True:
            time.sleep(poll_every)
            try:
                h = self.history(prompt_id)
                q = self.queue()
            except Exception:
                continue  # transient API lag under GPU load - keep waiting
            if h:
                st = h.get("status", {})
                if st.get("completed") or st.get("status_str") == "success":
                    return h
                if st.get("status_str") == "error":
                    raise RuntimeError(f"execution error: {json.dumps(st)[:400]}")
                stalled = 0
            else:
                if not q["running"]:
                    stalled += 1
                    if stalled >= stall_polls:
                        raise RuntimeError(
                            f"job {prompt_id} vanished from the queue without history "
                            "(process died or job was cleared)")
                else:
                    stalled = 0
            if time.time() - t0 > max_s:
                raise RuntimeError(f"timeout after {max_s:.0f}s: {prompt_id}")

    def render(self, graph: dict[str, Any], max_s: float = 1800.0,
               client_id: str = "h3turing") -> dict[str, Any]:
        """Submit + wait. Convenience for one-shot scripts."""
        pid = self.submit(graph, client_id=client_id)
        return self.wait(pid, max_s=max_s)
