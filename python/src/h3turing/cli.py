"""Command-line interface.

    h3turing doctor  [--base URL] [--models-dir DIR]
    h3turing run     --tier TIER | --workflow FILE [--image FILE] [--seed N]
                     [--prompt TEXT] [--prefix STR] [--width W] [--height H]
                     [--length F] [--dry-run] [--log-path FILE] [--base URL] [--out FILE]
    h3turing bench   --a TIER --b TIER [--image FILE] [--seed N] [--prompt TEXT]
                     [--prefix STR] [--dry-run] [--log-path FILE] [--base URL] [--out FILE]
    h3turing chain   --jsonl FILE --comfy-output DIR --work-dir DIR
                     [--tier TIER | --workflow FILE] [--trim-frames 120] [--fps 24]
                     [--no-merge] [--base URL] [--max-s 1800]
    h3turing tiers

Exit codes: 0 = success, 1 = checks failed / runtime error, 2 = bad usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_PROMPT = ("cinematic wide shot, a lone swordsman walking through a misty "
                  "bamboo forest at dawn, natural ambient audio")


def _preview_image_ref(image_path: str, subfolder: str) -> str:
    from .client import PROTECTED_DEFAULT_IMAGE
    p = Path(image_path)
    if not p.is_file():
        raise FileNotFoundError(f"image not found: {p}")
    if p.name.lower() == PROTECTED_DEFAULT_IMAGE:
        raise ValueError(
            f"refusing to upload or overwrite protected default image: {PROTECTED_DEFAULT_IMAGE}"
        )
    sub = (subfolder or "").strip().strip("/\\").replace("\\", "/")
    return f"{sub}/{p.name}" if sub else p.name


def _prepare_image_ref(comfy, image_path: str | None, subfolder: str, dry_run: bool) -> str | None:
    if not image_path:
        return None
    preview = _preview_image_ref(image_path, subfolder)
    if dry_run:
        return preview
    from .client import uploaded_image_ref
    resp = comfy.upload_image(image_path, subfolder=subfolder, overwrite=False)
    ref = uploaded_image_ref(resp)
    print(f"[upload] {image_path} -> {ref} (type={resp.get('type', 'input')})", flush=True)
    return ref


def _apply_common(graph: dict, *, prompt: str, seed: int, image_ref: str | None = None,
                  prefix: str | None = None, width: int | None = None,
                  height: int | None = None, length: int | None = None) -> dict:
    from .workflows import set_image, set_output_prefix, set_prompt, set_seed, set_video_size
    set_prompt(graph, prompt)
    set_seed(graph, seed)
    if image_ref is not None:
        set_image(graph, image_ref)
    if prefix:
        set_output_prefix(graph, prefix)
    if width is not None or height is not None or length is not None:
        set_video_size(graph, width=width, height=height, length=length)
    return graph


def _cmd_doctor(args) -> int:
    from . import doctor
    ok = doctor.report(base=args.base, models_dir=args.models_dir)
    return 0 if ok else 1


def _cmd_tiers(_args) -> int:
    from .tiers import TIERS
    print(f"{'key':<12} {'route':<5} {'T8':<3} {'repro':<5} {'measured':>9}  env")
    for key, t in sorted(TIERS.items()):
        print(f"{key:<12} {t.route:<5} {'yes' if t.t8 else 'no':<3} "
              f"{'yes' if t.reproducible else 'NO':<5} {t.measured_s:>7}s  {t.env}")
    print("\ndraft tiers (T8) are NOT same-seed reproducible - finals only from plain tiers")
    return 0


def _cmd_run(args) -> int:
    from .benchmark import run_once, save_report
    from .client import ComfyUI
    from .tiers import get
    from .workflows import inspect_graph, load

    if args.tier and args.workflow:
        raise ValueError("pass either --tier or --workflow, not both")
    if not args.tier and not args.workflow:
        raise ValueError("must pass --tier or --workflow")

    if args.tier:
        tier = get(args.tier)
        source = tier.workflow
        label = tier.key
    else:
        source = args.workflow
        label = Path(args.workflow).stem

    comfy = ComfyUI(base=args.base)
    image_ref = _prepare_image_ref(comfy, args.image, args.image_subfolder, args.dry_run)
    graph = load(source)
    _apply_common(
        graph,
        prompt=args.prompt,
        seed=args.seed,
        image_ref=image_ref,
        prefix=args.prefix,
        width=args.width,
        height=args.height,
        length=args.length,
    )
    summary = inspect_graph(graph)
    if args.dry_run:
        payload = {
            "dry_run": True,
            "label": label,
            "workflow": str(source),
            "base": args.base,
            **summary,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(
        f"[run] {label} | seed={summary['seeds']} | images={summary['images']} | prefix={summary['prefixes']}",
        flush=True,
    )
    res = run_once(comfy, graph, label=label, log_path=args.log_path, max_s=args.max_s)
    print(f"[{label}] {res.wall_s:.1f}s hits={res.cache_hits or '-'} outputs={res.outputs}", flush=True)
    if args.out:
        save_report(
            {label: res},
            args.out,
            meta={
                "label": label,
                "workflow": str(source),
                "seed": args.seed,
                "image": image_ref,
                "prefix": args.prefix,
                "sizes": summary["sizes"],
            },
        )
        print("report saved:", args.out)
    return 0


def _cmd_bench(args) -> int:
    from .benchmark import ab_pair, save_report, speedup
    from .client import ComfyUI
    from .tiers import get
    from .workflows import inspect_graph, load

    comfy = ComfyUI(base=args.base)
    image_ref = _prepare_image_ref(comfy, args.image, args.image_subfolder, args.dry_run)
    graphs = {}
    summaries = {}
    for label, key in (("control", args.a), ("treatment", args.b)):
        tier = get(key)
        g = load(tier.workflow)
        arm_prefix = f"{args.prefix}_{label}" if args.prefix else None
        arm_image = image_ref if tier.route == "i2v" else None
        _apply_common(
            g,
            prompt=args.prompt,
            seed=args.seed,
            image_ref=arm_image,
            prefix=arm_prefix,
            width=args.width,
            height=args.height,
            length=args.length,
        )
        graphs[label] = g
        summaries[label] = inspect_graph(g)

    if args.dry_run:
        print(json.dumps({"dry_run": True, "a": args.a, "b": args.b, "arms": summaries},
                         ensure_ascii=False, indent=2))
        return 0

    print(f"A/B: {args.a} (control) vs {args.b} (treatment) | seed {args.seed}", flush=True)
    results = ab_pair(comfy, graphs, log_path=args.log_path, max_s=args.max_s)
    delta = speedup(results["control"], results["treatment"])
    print(f"\n=> treatment {delta:+.1f}% vs control "
          f"({results['treatment'].wall_s:.0f}s vs {results['control'].wall_s:.0f}s)")
    if args.out:
        save_report(results, args.out, meta={"a": args.a, "b": args.b, "seed": args.seed, "image": image_ref})
        print("report saved:", args.out)
    return 0


def _cmd_chain(args) -> int:
    from .client import ComfyUI
    from .pipeline import run_chain

    if args.tier and args.workflow:
        raise ValueError("pass either --tier or --workflow, not both")
    comfy = ComfyUI(base=args.base)
    run_chain(
        args.jsonl,
        comfy,
        comfy_output_dir=args.comfy_output,
        work_dir=args.work_dir,
        default_tier=args.tier,
        default_workflow=args.workflow,
        trim_frames=args.trim_frames,
        fps=args.fps,
        max_s=args.max_s,
        merge=not args.no_merge,
        require_audio=not args.allow_silent,
    )
    return 0


def _add_render_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--image", default=None,
                   help="local first-frame image to upload via /upload/image and inject into LoadImage")
    p.add_argument("--image-subfolder", default="h3turing",
                   help="ComfyUI input subfolder for uploaded images (default: h3turing)")
    p.add_argument("--prefix", default=None, help="override SaveVideo filename_prefix")
    p.add_argument("--width", type=int, default=None, help="override video width")
    p.add_argument("--height", type=int, default=None, help="override video height")
    p.add_argument("--length", type=int, default=None, help="override video frame length")
    p.add_argument("--dry-run", action="store_true",
                   help="validate inputs and print resolved image/seed/prefix without submitting")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="h3turing",
        description="Field-tested toolkit for MiniMax H3 on Turing GPUs (see the handbook)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="pre-production checks (ComfyUI alive, queue, T8 node, weights)")
    d.add_argument("--base", default="http://127.0.0.1:8188")
    d.add_argument("--models-dir", default=None, help="ComfyUI models dir for weight checks")

    r = sub.add_parser("run", help="run a single tier or custom API workflow JSON")
    r.add_argument("--tier", default=None, help="tier key or alias (e.g. i2v-ultra)")
    r.add_argument("--workflow", default=None, help="path to an API-format workflow JSON")
    r.add_argument("--seed", type=int, default=3013)
    r.add_argument("--prompt", default=DEFAULT_PROMPT)
    r.add_argument("--log-path", default=None, help="ComfyUI server log for T8 cache-hit parsing")
    r.add_argument("--base", default="http://127.0.0.1:8188")
    r.add_argument("--max-s", type=float, default=1800.0)
    r.add_argument("--out", default=None, help="save JSON report to this path")
    _add_render_args(r)

    b = sub.add_parser("bench", help="same-seed A/B benchmark between two tiers")
    b.add_argument("--a", required=True, help="control tier key (e.g. t2v-final)")
    b.add_argument("--b", required=True, help="treatment tier key (e.g. t2v-draft)")
    b.add_argument("--seed", type=int, default=3013)
    b.add_argument("--prompt", default=DEFAULT_PROMPT)
    b.add_argument("--log-path", default=None,
                   help="ComfyUI server log for cache-hit parsing (T8 verbose=True required)")
    b.add_argument("--base", default="http://127.0.0.1:8188")
    b.add_argument("--max-s", type=float, default=1800.0)
    b.add_argument("--out", default=None, help="save JSON report to this path")
    _add_render_args(b)

    c = sub.add_parser("chain", help="run a resumable multi-shot JSONL chain with relay frames and merge")
    c.add_argument("--jsonl", required=True, help="JSONL shot manifest")
    c.add_argument("--comfy-output", required=True, help="ComfyUI output directory to locate rendered clips")
    c.add_argument("--work-dir", required=True, help="directory for chain_state.json, relay frames, and merged video")
    c.add_argument("--tier", default=None, help="default tier for shots without per-shot tier/workflow")
    c.add_argument("--workflow", default=None, help="default API workflow JSON for shots")
    c.add_argument("--trim-frames", type=int, default=120, help="frames to keep per shot before merge (default: 120)")
    c.add_argument("--fps", type=float, default=24.0, help="target fps (default: 24)")
    c.add_argument("--no-merge", action="store_true", help="skip trim/concat/ffprobe merge step")
    c.add_argument("--allow-silent", action="store_true", help="do not fail ffprobe verification if audio is absent")
    c.add_argument("--base", default="http://127.0.0.1:8188")
    c.add_argument("--max-s", type=float, default=1800.0)

    sub.add_parser("tiers", help="list the six tiers with measured timings")

    args = p.parse_args(argv)
    handlers = {
        "doctor": _cmd_doctor,
        "run": _cmd_run,
        "bench": _cmd_bench,
        "chain": _cmd_chain,
        "tiers": _cmd_tiers,
    }
    try:
        return handlers[args.cmd](args)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except (RuntimeError, ValueError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
