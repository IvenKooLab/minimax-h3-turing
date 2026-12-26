# 11 · pi-H3 1.5 (2-Step + DWD) Field Report on RTX 2080 Ti 22GB

> Field measurements collected in December 2026 on a consumer Turing (`sm_75`) RTX 2080 Ti 22GB inside an isolated ComfyUI testbed: ComfyUI `0.45.0` baseline audit, pi-H3 1.5 quantization/encoder/decoder compatibility matrix, separate 640×352 and 864×480 warm benchmarks, live 3-shot JSONL relay chaining (360 frames / 24 fps / 15 s), and an `Open-H3-Regenerate-2K-IC` single-GPU memory audit. **Unmeasured entries are explicitly left blank (`—`).**

---

## 1. Environment & Software Stack

| Dimension | Measured Configuration |
|---|---|
| GPU / Driver | NVIDIA GeForce RTX 2080 Ti 22GB (Turing `sm_75`, 22528 MiB), Driver `610.88` (CUDA UMD 13.3) |
| Host RAM | 64 GiB (65346 MB) system RAM |
| Python / PyTorch | Python `3.13.11` · `torch 2.9.1+cu130` (CUDA 13.0) · `comfy-kitchen 0.2.41` · `comfy-aimdo 0.6.0` |
| ComfyUI | `0.45.0` (isolated test directory; production ComfyUI, Python environment, and existing weights untouched) |
| Key Custom Nodes | `ComfyUI-piFlow` `v1.4.3` (commit `faeb857`), `ComfyUI-ClipProj`, `comfyui-minimax-h3-blockcache-T8` (v1.0.4+) |
| Launch Flags | `--listen 127.0.0.1 --port 8188 --reserve-vram 2.5 --vram-headroom 0.5 --disable-pinned-memory` |
| Attention & Schedule | PyTorch dense attention (BlockSparseAttention, T8, PDD, Turbo all disabled); official pi-H3 1.5 schedule `steps=2, min_raw_t=0.0, max_raw_t=1.0, final_step_size_scale=0.5` |
| Weight Files Verified | `minimax_h3_fl2va_pruned_int8_convrot.safetensors` (19.53 GB), `minimax_h3_fl2va_pruned_w4a8_mixed.safetensors` (11.68 GB), `pi_h3_1_5_2step_adapter.safetensors` (0.47 GB), `pi_h3_1_5_2step_dwd_adapter_int8_convrot.safetensors` (2.04 GB), `qwen3vl_4b_fp8_scaled.safetensors` (4.88 GB) + `mmh3-4b-ClipProj-celeb-mlp.safetensors` (0.28 GB), `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` (25.28 GB), `minimax_h3_video_vae_fp16.safetensors` (4.85 GB), `minimax_h3_video_vae_int8_convrot.safetensors` (2.62 GB), `minimax_h3_audio_vae_fp32.safetensors` (0.56 GB) |

> **Schedule Parameter Verification**: `ComfyUI-piFlow` v1.4.3 (`pi-H3 1.5`) simplified the sampling schedule to `max_raw_t=1.0`, `final_step_size_scale=0.5` (replacing older `pi-H3 1.0` / manual `0.93` / `0.6` settings). Using the official 1.5 values noticeably eliminates the ~2-second initial kick-hold freeze seen with `0.93 / 0.6`.

> **RMSNorm Dtype Warning**: Windows 2080Ti 22GB (`torch 2.9.1+cu130`) reproduces the same `UserWarning: Mismatch dtype between input and weight: input dtype = float, weight dtype = struct c10::BFloat16, Cannot dispatch to fused implementation.` on the first sampling run of a process (emitted once per Python process). With warm 352p already at `67.5 s` and 480p at `207 s`, custom kernel patching is not justified yet.

---

## 2. Baseline Verification & ComfyUI 0.45.0 Pitfalls

### 2.1 Why `i2v-ultra` (PDD Ref2VA 8-Step + T8) Fails on ComfyUI 0.45.0

Running the incumbent `i2v-ultra` baseline (640×352, 124 frames, seeds 169/170/171/172) on ComfyUI `0.45.0` failed **4/4 times at `SamplerCustomAdvanced` (node `11`) on the first T8 cache hit (step 2)**, exposing three stacked issues:

1. **Stale `.bak-v103` Shadowing (existing install only)**: A leftover `comfyui-minimax-h3-blockcache-T8-main.bak-v103` folder inside `custom_nodes/` shadows the newer T8 pack and crashes on cache hit with `cleanup_prefetched_modules() missing 1 required positional argument: 'comfy_modules'`.
2. **ComfyUI 0.45.0 `FinalLayer.forward` Signature Break**: Even in a clean isolated install with only T8 v1.0.4+, ComfyUI 0.45.0 (`comfy/ldm/minimax/model.py:349`) replaced the 7th parameter `(shift_video, shift_audio)` with `grids` (decreasing sigma grids per stream). T8 still passes two floats on cache hit, causing `grids[0][k]` to raise `TypeError: 'float' object is not subscriptable` whenever `pdd_steps > 1`.
3. **W4A8 + Ref2VA PDD LoRA 50-Layer Error Persists**: `diffusion_model.blocks.{0..49}.adaln_proj.linear.weight` still logs `ERROR lora ... shape '[96768, 8]' is invalid for input of size 260112384` (see [09](09-pdd-backport.md) and upstream `#16420`).

### 2.2 New Pitfall: In-Place PDD Resizing-LoRA Cache Contamination

If a ComfyUI server runs a PDD resizing LoRA (which expands `final_layer.audio_out` in-place from `[32]` to `[1024]`) and aborts mid-sampling without unpatching, switching to `pi-H3 1.5` in the same session hits the cached `UNETLoader` and fails inside `Load LakonLab Adapter` (node `39`):

```text
ValueError: Adapter tensor final_layer.audio_out.bias has shape (32,), expected (1024,). Partial replacement is not supported.
```

Inspecting the raw safetensors headers confirmed both W4A8 and INT8 ConvRot store `[32]` on disk. Calling `POST /free` (`{"unload_models": true, "free_memory": true}`) or restarting ComfyUI clears the contaminated cache and allows W4A8 + `pi-H3 1.5` to run cleanly.

---

## 3. pi-H3 1.5 Compatibility Matrix (640×352 · 124 Frames · Seed 170)

All runs performed on clean state with T8, PDD, Turbo, and SparseAttention disabled (never stack existing Turbo/PDD LoRAs onto a pi-H3 adapter):

| Stack (Base + Encoder + Decoder) | Status | `ERROR lora` | `Prompt executed` | Sampling | Peak VRAM | Peak RAM | Verdict |
|---|---|---|---|---|---|---|---|
| `W4A8 mixed` + `4B ClipProj` + std VAE (`fp16`) | ✅ pass | `0` | `171.5 s` (cold) | `2/2 in 01:20 (40.3s/it)` | `21335 MiB` | `32094 MiB` | Works cleanly; W4 unpack overhead |
| `W4A8 mixed` + `4B ClipProj` + DWD (`int8_convrot`) | ✅ pass | `0` | `153.9 s` | `2/2 in 01:38 (49.3s/it)` | `21304 MiB` | `36489 MiB` | Works; slower than INT8 ConvRot base |
| `INT8 ConvRot` + `4B ClipProj` + std VAE (`fp16`) | ✅ pass | `0` | **`82.8 s`** | `2/2 in 00:53 (26.7s/it)` | `21205 MiB` | `34094 MiB` | **Fast + sharpest fine line art** |
| `INT8 ConvRot` + `4B ClipProj` + DWD (`int8_convrot`) | ✅ pass | `0` | **`90.6 s`** (1st DWD/VAE load) | `2/2 in 01:25 (43.0s/it)` | `21328 MiB` | `34537 MiB` | **Fastest warm (`67.5 s`), recommended** |
| `INT8 ConvRot` + `32B INT8 TE` + DWD (`int8_convrot`) | ✅ pass | `0` | `116.8 s` (incl. 25.9 GB 32B load) | `2/2 in 01:14 (37.4s/it)` | `21404 MiB` | `34862 MiB` | Separate 32B route works cleanly |

**Key Finding**: On RTX 2080 Ti (Turing `sm_75` + `comfy_kitchen` CUDA backend), **`INT8 ConvRot` runs pi-H3 1.5 ~1.7×–2× faster than `W4A8`** via native `int8_linear` without W4 unpacking, and the handbook's `4B ClipProj` text-encoder route works natively with zero `ERROR lora`.

---

## 4. Cold & Paired Warm Benchmarks (352p and 480p Separated)

### 4.1 640×352 · 124 Frames · 24 fps (Cold Seed 169 + Warm Seeds 170/171/172)

> Note: Timings compare full end-to-end routes (including quantization format, encoder/VAE, and decoder head differences); speed differences are not attributable to step count alone.

| Route | State / Seed | Status | `Prompt executed` | End-to-End `wall` | Sampling | Peak VRAM | Peak RAM | Same-Seed Repro |
|---|---|---|---|---|---|---|---|---|
| `i2v-ultra` (PDD Ref2VA 8-step+T8, 0.45.0) | Cold 169 / Warm 170–172 | ❌ 4/4 failed | — | — | Step 2 `FinalLayer` TypeError | `21232 MiB` | `29530 MiB` | ❌ |
| `i2v-ultra` (historical master@345c919 ref) | Warm (docs/10) | ✅ ref | — | `192 s` | 8 steps (T8 6/8 hits) | — | — | ❌ |
| `i2v-draft` (W4A8 + 4B + Turbo 4-step+T8, 0.45.0) | Cold `169` (post-`/free`) | ✅ | `168.20 s` | `170.13 s` | `4/4 in 00:45` (T8 `2/4` hits, 0 errs) | `21239 MiB` | `27552 MiB` | ❌ |
| `i2v-draft` (W4A8 + 4B + Turbo 4-step+T8, 0.45.0) | Warm `170` | ✅ | `112.79 s` | `115.23 s` | `4/4 in 00:48` (T8 `2/4` hits) | `21006 MiB` | `27755 MiB` | ❌ |
| `i2v-draft` (W4A8 + 4B + Turbo 4-step+T8, 0.45.0) | Warm `171` | ✅ | `113.73 s` | `115.26 s` | `4/4 in 00:49` (T8 `2/4` hits) | `21004 MiB` | `28034 MiB` | ❌ |
| `i2v-draft` (W4A8 + 4B + Turbo 4-step+T8, 0.45.0) | Warm `172` | ✅ | `119.91 s` | `120.18 s` | `4/4 in 00:52` (T8 `2/4` hits) | `21029 MiB` | `27915 MiB` | ❌ |
| **`i2v-draft` 352p Warm Mean (0.45.0 control)** | `170 / 171 / 172` | Fail rate `0/3` | **`115.48 s`** | **`116.89 s`** | T8 `2/4` hits | `21029 MiB` | `28034 MiB` | ❌ |
| **`pi-H3 1.5 DWD` (INT8 + 4B ClipProj)** | Cold `169` (post-`/free`) | ✅ | `93.30 s` | `95.13 s` | `2/2 in 01:03 (31.6s/it)` | `21195 MiB` | `34169 MiB` | ✅ |
| **`pi-H3 1.5 DWD` (INT8 + 4B ClipProj)** | Warm `170` | ✅ | **`66.94 s`** | `70.12 s` | `2/2 in 01:07 (33.9s/it)` | `21249 MiB` | `34175 MiB` | ✅ |
| **`pi-H3 1.5 DWD` (INT8 + 4B ClipProj)** | Warm `171` | ✅ | **`67.45 s`** | `70.16 s` | `2/2 in 01:08 (34.4s/it)` | `21241 MiB` | `34107 MiB` | ✅ |
| **`pi-H3 1.5 DWD` (INT8 + 4B ClipProj)** | Warm `172` | ✅ | **`68.17 s`** | `70.14 s` | `2/2 in 01:09 (34.7s/it)` | `21249 MiB` | `34137 MiB` | ✅ |
| **`pi-H3 1.5 DWD` 352p Warm Mean** | `170 / 171 / 172` | Fail rate `0/3` | **`67.52 s`** | **`70.14 s`** | — | `21249 MiB` | `34175 MiB` | ✅ |

### 4.2 864×480 · 124 Frames · 24 fps (Separate Dataset — Not Mixed with 352p)

| Route | Seed | Status | `Prompt executed` | End-to-End `wall` | Sampling | Peak VRAM | Peak RAM |
|---|---|---|---|---|---|---|---|
| `pi-H3 1.5 DWD` (INT8 + 4B ClipProj) | Warm `170` | ✅ | `200.70 s` | `205.21 s` | `2/2 in 03:21 (100.6s/it)` | `21288 MiB` | `34862 MiB` |
| `pi-H3 1.5 DWD` (INT8 + 4B ClipProj) | Warm `171` | ✅ | `198.17 s` | `200.25 s` | `2/2 in 03:22 (101.1s/it)` | `21258 MiB` | `34904 MiB` |
| `pi-H3 1.5 DWD` (INT8 + 4B ClipProj) | Warm `172` | ✅ | `222.33 s` | `225.33 s` | `2/2 in 03:50 (115.4s/it)` | `21338 MiB` | `35075 MiB` |
| **480p Warm Mean** | `170 / 171 / 172` | Fail rate `0/3` | **`207.07 s`** | **`210.26 s`** | — | `21338 MiB` | `35075 MiB` |
| Colab T4 Reference (32B NVFP4 + DWD, incl. init) | `170` | ✅ | `600 s` | — | — | `14912 MiB` | `12975 MiB` |

> **Direct 0.45.0 Route Comparison (`pi-H3 1.5 DWD` vs `i2v-draft` 4-step Turbo + T8)**:
> - **End-to-end speed**: Warm mean `67.52 s` vs `115.48 s` (**−41.5%, 1.71× faster**) while restoring **full same-seed reproducibility** (no T8 trajectory fork);
> - **RAM trade-off**: INT8 ConvRot base (`19.5 GB`) peaks at `34.2 GiB` RAM vs `28.0 GiB` for W4A8 `i2v-draft` (comfortable headroom on a 64 GiB host);
> - **Visual & audio trade-off (seed 170 eyeball)**: `i2v-draft` preserves first-frame sharpness and obeys `No dialogue` more faithfully (SFX only, no pseudo-Japanese shouts), while `pi-H3 1.5 DWD` delivers stronger launch momentum and paving-slab physics, and at 864×480 surpasses 352p sharpness by a wide margin.

> **Visual & Audio Review Notes**:
> - **Impact contact & environment feedback**: Both 352p and 480p respond immediately without the 2-second leg-hold stall, delivering shutter buckling, paving-slab waves, and dust/debris kickup.
> - **Face drift**: Fine character markers soften during fast motion at 352p; **864×480 preserves facial likeness, line crispness, and limb separation markedly better**. Standard VAE is marginally sharper on thin line art than DWD.
> - **Audio**: Even with `No dialogue or music.` in `sound_effects:`, anime action scenes still trigger pseudo-Japanese battle shouts/dialogue in the native audio track; plan to mute/replace or duck vocals in post.

---

## 5. Live 3-Shot JSONL Chain Verification

Executed end-to-end with `h3turing chain` ([pipeline.py](../python/src/h3turing/pipeline.py)) using `workflows/h3_pih3_1_5_2step_dwd_api.json` at 640×352: shot 0 uploads the initial keyframe, shots 1 and 2 automatically extract 0-indexed frame `119` from the previous output, each clip is trimmed to its first `120` frames with synchronized audio, concatenated, and verified by `ffprobe`:

| Shot | First-Frame Source | Seed | `wall` | Status | Trimmed |
|---|---|---|---|---|---|
| `shot0` | Explicit upload (`h3turing/chain/...`) | `170` | `100.14 s` (incl. cold load) | ✅ `completed` | 120 f / 5.000 s |
| `shot1` | Auto relay frame `119` from `shot0` | `171` | `70.07 s` | ✅ `completed` | 120 f / 5.000 s |
| `shot2` | Auto relay frame `119` from `shot1` | `172` | `70.05 s` | ✅ `completed` | 120 f / 5.000 s |
| **Merged Final** | `ffmpeg concat` (synced A/V) | — | Total **`244.4 s`** (~4 min for 15 s) | ✅ `ffprobe` pass | **`640×352 · 360 frames · 24.0 fps · 15.000 s · AAC 15.000 s`** |

- Continuity review: Relay cuts at 00:05 and 00:10 preserve pose, lighting, and outfits cleanly across all three action beats (block & pushback → domino paving-slab counter-kick → ink impact frame & concrete wall smash).
- Unit test coverage ([test_pipeline.py](../python/tests/test_pipeline.py)): duplicate upload renaming, refusal to overwrite `h3_default_firstframe.png`, `--dry-run`, fail-stop on execution error, fail-stop on empty output, hash-verified resume, and real `ffmpeg`/`ffprobe` 360f/24fps/15s verification.

---

## 6. `Open-H3-Regenerate-2K-IC` Single-GPU Memory Audit

Before downloading, we audited [Efficient-Large-Model/Open-H3-Regenerate-2K-IC](https://huggingface.co/Efficient-Large-Model/Open-H3-Regenerate-2K-IC) (`config.json`, `infer/infer.py`, `infer/requirements.txt`, and repository file sizes):

| Component | Repo Size | Precision / Role |
|---|---|---|
| `base_model/text_encoder/` | **`66.73 GB`** | Qwen3-VL 32B BF16 (14 shards) |
| `base_model/transformer_ref/` | **`66.28 GB`** | MiniMax-H3 Ref2VA BF16 (14 shards) |
| `base_model/vae/` | `10.42 GB` | Released H3 VAE |
| `lora/` | `12.34 GB` | HyperFlow 8-step + LMS Sharp r64 + IC LoRA (rank 384, FP32) |
| `vae_fast/` | `6.47 GB` | Fast H3 VAE v2 (24-layer non-causal) |
| `latent_upsampler/` | `0.69 GB` | 3D-Conv latent upscaler (`up3`/`up4` init) |
| **Total Repository** | **`162.94 GB`** | Official invocation: `torchrun --nproc_per_node 8 infer.py` (FSDP + Ulysses CP) |

**Single-GPU 2080 Ti 22GB Verdict: ❌ Stock `infer.py` Cannot Load**

1. **Hard VRAM & RAM Exceedance**: On `world == 1`, `infer/infer.py` performs no CPU offloading, dynamic VRAM streaming, or quantization—it calls `model.to(device).eval()` directly on the `66.28 GB` BF16 `transformer_ref` with three merged LoRAs (>3× the 22 GB VRAM budget), and Stage 1 loads the `66.73 GB` BF16 `text_encoder` (exceeding the ~46 GiB free RAM on a 64 GiB host).
2. **Runtime & Architecture Mismatch**: `infer/requirements.txt` requires `torch>=2.10`, bleeding-edge `diffusers` (`0.40.0.dev0`), and Hopper-targeted FlashAttention-3 `kernels` (unsupported on Turing `sm_75`).
3. **Future Porting Path (Unmeasured — Explicitly Left Blank `—`)**: Running 2K-IC refinement on 22 GB requires porting its LoRAs and `latent_upsampler` into ComfyUI's quantized `minimax_h3_ref2va_pruned_int8_convrot` (19.5 GB) + dynamic-VRAM pipeline along with reference-row `anchor` packing and HyperFlow `endpoint_timesteps` support. 768p / 1080p / 2K refinement timings remain explicitly blank (`—`).
