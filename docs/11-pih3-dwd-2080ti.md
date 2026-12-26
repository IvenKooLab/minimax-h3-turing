# 11 · RTX 2080 Ti 22GB 上的 π-H3 1.5（两步 + DWD）实测报告

> 本页记录 2026-12 在消费级 Turing（`sm_75`）RTX 2080 Ti 22GB 独立隔离测试环境上的完整实测：含 ComfyUI `0.45.0` 基线核验、π-H3 1.5 量化/编码器/解码器兼容矩阵、640×352 与 864×480 分离热测、三镜 JSONL 自动接力串联（360 帧 / 24 fps / 15s）以及 `Open-H3-Regenerate-2K-IC` 单卡内存审计。**未实测项明确留空（`—`），不推算。**

---

## 1. 环境与软件栈记录

| 维度 | 实测配置 |
|---|---|
| GPU / 驱动 | NVIDIA GeForce RTX 2080 Ti 22GB（Turing `sm_75`，22528 MiB），驱动 `610.88`（CUDA UMD 13.3） |
| 主机内存 | 64 GiB（65346 MB）系统 RAM |
| Python / PyTorch | Python `3.13.11` · `torch 2.9.1+cu130`（CUDA 13.0）· `comfy-kitchen 0.2.41` · `comfy-aimdo 0.6.0` |
| ComfyUI | `0.45.0`（独立隔离实例，不改动原生产环境、Python 与既有权重） |
| 关键插件版本 | `ComfyUI-piFlow` `v1.4.3`（commit `faeb857`）、`ComfyUI-ClipProj`、`comfyui-minimax-h3-blockcache-T8`（v1.0.4+） |
| 启动参数 | `--listen 127.0.0.1 --port 8188 --reserve-vram 2.5 --vram-headroom 0.5 --disable-pinned-memory` |
| 注意力与调度 | PyTorch 稠密注意力（禁用 BlockSparseAttention / T8 / PDD / Turbo）；π-H3 1.5 官方调度 `steps=2, min_raw_t=0.0, max_raw_t=1.0, final_step_size_scale=0.5` |
| 实测权重文件名 | `minimax_h3_fl2va_pruned_int8_convrot.safetensors`（19.53 GB）、`minimax_h3_fl2va_pruned_w4a8_mixed.safetensors`（11.68 GB）、`pi_h3_1_5_2step_adapter.safetensors`（0.47 GB）、`pi_h3_1_5_2step_dwd_adapter_int8_convrot.safetensors`（2.04 GB）、`qwen3vl_4b_fp8_scaled.safetensors`（4.88 GB）+ `mmh3-4b-ClipProj-celeb-mlp.safetensors`（0.28 GB）、`qwen3vl_32b_minimax_h3_int8_convrot.safetensors`（25.28 GB）、`minimax_h3_video_vae_fp16.safetensors`（4.85 GB）、`minimax_h3_video_vae_int8_convrot.safetensors`（2.62 GB）、`minimax_h3_audio_vae_fp32.safetensors`（0.56 GB） |

> **调度参数版本差异核对**：`ComfyUI-piFlow` v1.4.3（`pi-H3 1.5`）官方工作流与文档已将调度简化为 `max_raw_t=1.0`、`final_step_size_scale=0.5`（而非早期 `pi-H3 1.0` / 云端脚本手填的 `0.93` / `0.6`）。实测 1.5 调度参数下首镜起手即破招反击，明显缓解了旧参数前 2 秒抬腿定格的问题。

> **RMSNorm dtype 警告复现**：Windows 2080Ti 22GB（`torch 2.9.1+cu130`）在进程首次采样时同样触发 `UserWarning: Mismatch dtype between input and weight: input dtype = float, weight dtype = struct c10::BFloat16, Cannot dispatch to fused implementation.`（PyTorch 每进程仅打印一次）。当前热跑 352p 仅 `67.5s`、480p `207s`，暂不建议为此私改内核。

---

## 2. 基线核验与 ComfyUI 0.45.0 现场排坑

### 2.1 `i2v-ultra`（PDD Ref2VA 8 步 + T8）在 ComfyUI 0.45.0 上的失败定位

在 0.45.0 上复跑原基线 `i2v-ultra`（640×352，124 帧，seed 169/170/171/172）**4/4 全部在第 2 步缓存命中时于 `SamplerCustomAdvanced`（节点 `11`）崩溃**，定位出三层叠加问题：

1. **旧备份目录遮蔽（仅现用目录）**：若 `custom_nodes/` 中残留 `comfyui-minimax-h3-blockcache-T8-main.bak-v103`，加载时会遮蔽新版 T8，在缓存命中时因 `cleanup_prefetched_modules()` 缺 `comfy_modules` 参数崩溃。
2. **ComfyUI 0.45.0 `FinalLayer.forward` 签名断裂**：即使在只装新版 T8（v1.0.4+）的干净隔离环境，ComfyUI 0.45.0 的 `comfy/ldm/minimax/model.py:349` 已将第 7 参数由 `(shift_video, shift_audio)` 改为 `grids`（每路递减 sigma 序列）。T8 缓存命中时仍传入两个 float，导致 PDD 多头模式（`pdd_steps > 1`）执行 `grids[0][k]` 抛出 `TypeError: 'float' object is not subscriptable`。
3. **W4A8 + Ref2VA PDD LoRA 50 层报错仍在**：`diffusion_model.blocks.{0..49}.adaln_proj.linear.weight` 仍持续打印 `ERROR lora ... shape '[96768, 8]' is invalid for input of size 260112384`（见 [09](09-pdd-backport.md) 与上游 `#16420`）。

### 2.2 高危新坑：PDD Resizing LoRA 导致同进程 `UNETLoader` 缓存污染

若在同一 ComfyUI 进程内先跑过 PDD resizing LoRA（把 `final_layer.audio_out` 从 `[32]` 原地扩展到 `[1024]`）且中途异常退出未还原，后续切换到 `pi-H3 1.5` 并命中 `UNETLoader` 缓存时，`Load LakonLab Adapter`（节点 `39`）会直接报错：

```text
ValueError: Adapter tensor final_layer.audio_out.bias has shape (32,), expected (1024,). Partial replacement is not supported.
```

核对磁盘 safetensors 文件头确认 W4A8 与 INT8 ConvRot 磁盘原状均为 `[32]`。调用 `POST /free`（`{"unload_models": true, "free_memory": true}`）清理缓存或重启 ComfyUI 后，W4A8 + `pi-H3 1.5` 立即恢复正常。

---

## 3. π-H3 1.5 兼容性矩阵（640×352 · 124 帧 · seed 170）

全部在干净状态、禁用 T8/PDD/Turbo/稀疏注意力下实测（切勿将现有 4 步 Turbo 或 8 步 PDD LoRA 叠加在 `pi-H3` 适配器上）：

| 组合（底模 + 编码器 + 解码） | 状态 | `ERROR lora` | 执行耗时 (`Prompt executed`) | 采样阶段 | 峰值显存 | 峰值 RAM | 结论 |
|---|---|---|---|---|---|---|---|
| `W4A8 mixed` + `4B ClipProj` + 普通 VAE (`fp16`) | ✅ 通过 | `0` | `171.5 s`（冷） | `2/2 in 01:20 (40.3s/it)` | `21335 MiB` | `32094 MiB` | 可用，但 W4 解包开销大 |
| `W4A8 mixed` + `4B ClipProj` + DWD (`int8_convrot`) | ✅ 通过 | `0` | `153.9 s` | `2/2 in 01:38 (49.3s/it)` | `21304 MiB` | `36489 MiB` | 可用，同卡慢于 INT8 ConvRot 底模 |
| `INT8 ConvRot` + `4B ClipProj` + 普通 VAE (`fp16`) | ✅ 通过 | `0` | **`82.8 s`** | `2/2 in 00:53 (26.7s/it)` | `21205 MiB` | `34094 MiB` | **快且细线条最锐** |
| `INT8 ConvRot` + `4B ClipProj` + DWD (`int8_convrot`) | ✅ 通过 | `0` | **`90.6 s`**（首载 DWD/VAE） | `2/2 in 01:25 (43.0s/it)` | `21328 MiB` | `34537 MiB` | **热跑最快（67.5s），推荐默认** |
| `INT8 ConvRot` + `32B INT8 TE` + DWD (`int8_convrot`) | ✅ 通过 | `0` | `116.8 s`（含 25.9 GB 32B 首载） | `2/2 in 01:14 (37.4s/it)` | `21404 MiB` | `34862 MiB` | 32B 路线独立可行，构图略稳 |

**核心发现**：在 2080Ti（Turing `sm_75` + `comfy_kitchen` CUDA 后端）上，**`INT8 ConvRot` 底模跑 `pi-H3 1.5` 比 `W4A8` 快约 1.7×–2×**（原生 `int8_linear` 省去 W4 解包），且 4B ClipProj 路线与 `pi-H3 1.5` 完全兼容、零 `ERROR lora`。

---

## 4. 冷启动与热跑配对实测（352p 与 480p 严格分离）

### 4.1 640×352 · 124 帧 · 24 fps（seed 169 冷启动 + 170/171/172 三次热跑）

> 说明：以下比较**整条路线端到端耗时**（包含不同量化格式、编码器/VAE 与解码头差异），不将差距单纯归因于步数。

| 路线 | 运行态 / Seed | 状态 | `Prompt executed` | 端到端 `wall` | 采样阶段 | 峰值显存 | 峰值 RAM | 同 seed 可复现 |
|---|---|---|---|---|---|---|---|---|
| `i2v-ultra`（PDD Ref2VA 8步+T8，0.45.0） | 冷 169 / 热 170–172 | ❌ 4/4 失败 | — | — | 第 2 步 `FinalLayer` TypeError | `21232 MiB` | `29530 MiB` | ❌ |
| `i2v-ultra`（历史 master@345c919 参考） | 热（docs/10） | ✅ 参考 | — | `192 s` | 8 步（T8 命中 6/8） | — | — | ❌ |
| `i2v-draft`（W4A8 + 4B + Turbo 4步+T8，0.45.0） | 冷 `169`（`/free` 后） | ✅ | `168.20 s` | `170.13 s` | `4/4 in 00:45`（T8 命中 `2/4`，0 报错） | `21239 MiB` | `27552 MiB` | ❌ |
| `i2v-draft`（W4A8 + 4B + Turbo 4步+T8，0.45.0） | 热 `170` | ✅ | `112.79 s` | `115.23 s` | `4/4 in 00:48`（T8 命中 `2/4`） | `21006 MiB` | `27755 MiB` | ❌ |
| `i2v-draft`（W4A8 + 4B + Turbo 4步+T8，0.45.0） | 热 `171` | ✅ | `113.73 s` | `115.26 s` | `4/4 in 00:49`（T8 命中 `2/4`） | `21004 MiB` | `28034 MiB` | ❌ |
| `i2v-draft`（W4A8 + 4B + Turbo 4步+T8，0.45.0） | 热 `172` | ✅ | `119.91 s` | `120.18 s` | `4/4 in 00:52`（T8 命中 `2/4`） | `21029 MiB` | `27915 MiB` | ❌ |
| **`i2v-draft` 352p 热跑均值（0.45.0 对照基线）** | `170 / 171 / 172` | 失败率 `0/3` | **`115.48 s`** | **`116.89 s`** | T8 命中 `2/4` | `21029 MiB` | `28034 MiB` | ❌ |
| **`pi-H3 1.5 DWD`（INT8 + 4B ClipProj）** | 冷 `169`（`/free` 后） | ✅ | `93.30 s` | `95.13 s` | `2/2 in 01:03 (31.6s/it)` | `21195 MiB` | `34169 MiB` | ✅ |
| **`pi-H3 1.5 DWD`（INT8 + 4B ClipProj）** | 热 `170` | ✅ | **`66.94 s`** | `70.12 s` | `2/2 in 01:07 (33.9s/it)` | `21249 MiB` | `34175 MiB` | ✅ |
| **`pi-H3 1.5 DWD`（INT8 + 4B ClipProj）** | 热 `171` | ✅ | **`67.45 s`** | `70.16 s` | `2/2 in 01:08 (34.4s/it)` | `21241 MiB` | `34107 MiB` | ✅ |
| **`pi-H3 1.5 DWD`（INT8 + 4B ClipProj）** | 热 `172` | ✅ | **`68.17 s`** | `70.14 s` | `2/2 in 01:09 (34.7s/it)` | `21249 MiB` | `34137 MiB` | ✅ |
| **`pi-H3 1.5 DWD` 352p 热跑均值** | `170 / 171 / 172` | 失败率 `0/3` | **`67.52 s`** | **`70.14 s`** | — | `21249 MiB` | `34175 MiB` | ✅ |

### 4.2 864×480 · 124 帧 · 24 fps（独立记录，不混入 352p）

| 路线 | Seed | 状态 | `Prompt executed` | 端到端 `wall` | 采样阶段 | 峰值显存 | 峰值 RAM |
|---|---|---|---|---|---|---|---|
| `pi-H3 1.5 DWD`（INT8 + 4B ClipProj） | 热 `170` | ✅ | `200.70 s` | `205.21 s` | `2/2 in 03:21 (100.6s/it)` | `21288 MiB` | `34862 MiB` |
| `pi-H3 1.5 DWD`（INT8 + 4B ClipProj） | 热 `171` | ✅ | `198.17 s` | `200.25 s` | `2/2 in 03:22 (101.1s/it)` | `21258 MiB` | `34904 MiB` |
| `pi-H3 1.5 DWD`（INT8 + 4B ClipProj） | 热 `172` | ✅ | `222.33 s` | `225.33 s` | `2/2 in 03:50 (115.4s/it)` | `21338 MiB` | `35075 MiB` |
| **480p 热跑均值** | `170 / 171 / 172` | 失败率 `0/3` | **`207.07 s`** | **`210.26 s`** | — | `21338 MiB` | `35075 MiB` |
| Colab T4 参考（32B NVFP4 + DWD，首镜含初始化） | `170` | ✅ | `600 s` | — | — | `14912 MiB` | `12975 MiB` |

> **同 0.45.0 环境下 `pi-H3 1.5 DWD` vs `i2v-draft`（4 步 Turbo + T8）端到端对比**：
> - **耗时**：热跑均值 `67.52 s` vs `115.48 s`（**−41.5%，快 1.71×**），且恢复了**同 seed 可复现**（不依赖 T8 分叉）；
> - **内存代价**：INT8 ConvRot 底模占 `19.5 GB` 磁盘 / `34.2 GiB` 峰值 RAM（对比 W4A8 `i2v-draft` 峰值 RAM `28.0 GiB`），在 64 GiB 内存主机上裕量充足；
> - **画质与音轨对比（seed 170 目检）**：`i2v-draft` 首帧锐度与无对白遵循度更好（仅音效与短促低音冲击，无伪日语喊声），但击退滑步幅度略弱；`pi-H3 1.5 DWD` 动作爆发与地砖反馈更强，864×480 锐度显著反超 352p。

> **画质与音轨目检结论**：
> - **接触帧与环境反馈**：352p 与 480p 在 1.5 官方调度下均无起手 2 秒定格，格挡瞬间卷帘门凹陷、踏步掀地砖与碎石飞溅反馈准确。
> - **脸漂移**：352p 高速动作下细微特征（如标志性尖角刘海）在 00:01 后易向通用二次元女角漂移；**864×480 锐度、脸部保持与肢体分离度明显更优**。普通 VAE 细线条略锐于 DWD。
> - **音轨注意事项**：即使在 `sound_effects:` 中写明 `No dialogue or music.`，动作漫场景的原生音轨仍普遍混入日漫风格喊叫/伪日语人声；成片需后期静音重铺或压人声处理。

---

## 5. 三镜 JSONL 自动化接力串联实测

通过 `h3turing chain`（实现见 [pipeline.py](../python/src/h3turing/pipeline.py)）执行三镜动作串联（`workflows/h3_pih3_1_5_2step_dwd_api.json`，640×352，首镜上传首帧图，第 2/3 镜默认提取上一镜第 `119` 帧（0-indexed）接力，每镜裁剪前 `120` 帧并同步裁剪音轨，合并后由 `ffprobe` 校验）：

| 镜头 | 首帧来源 | Seed | 耗时 (`wall`) | 状态 | 裁剪后 |
|---|---|---|---|---|---|
| `shot0` | 显式首帧上传（`h3turing/chain/...`） | `170` | `100.14 s`（含冷加载） | ✅ `completed` | 120 帧 / 5.000 s |
| `shot1` | 自动抽 `shot0` 第 119 帧 | `171` | `70.07 s` | ✅ `completed` | 120 帧 / 5.000 s |
| `shot2` | 自动抽 `shot1` 第 119 帧 | `172` | `70.05 s` | ✅ `completed` | 120 帧 / 5.000 s |
| **合并成片** | `ffmpeg concat`（同步音画） | — | 总计 **`244.4 s`**（约 4 分钟出 15 秒） | ✅ `ffprobe` 通过 | **`640×352 · 360 帧 · 24.0 fps · 15.000 s · AAC 15.000 s`** |

- 串联目检：00:05 与 00:10 两个接力切点姿态、光影和服装连续性良好，三镜完整呈现「格挡击退 → 地砖波浪冲刺反踢 → 水墨冲击帧破墙落定」的动作弧线。
- 断点续跑与容错单测（[test_pipeline.py](../python/tests/test_pipeline.py)）全覆盖：`/upload/image` 重名自动改名注入、拒绝覆盖 `h3_default_firstframe.png`、`--dry-run`、执行失败停在当前镜、空输出停在当前镜、以及基于 `input_hash` + 输出完整性的断点续跑。

---

## 6. `Open-H3-Regenerate-2K-IC` 单卡加载与内存审计

按规范在下载前先对 [Efficient-Large-Model/Open-H3-Regenerate-2K-IC](https://huggingface.co/Efficient-Large-Model/Open-H3-Regenerate-2K-IC) 的 `config.json`、`infer/infer.py`、`infer/requirements.txt` 与仓内文件体积做了完整静态审计：

| 组件 | 仓内总大小 | 精度 / 用途 |
|---|---|---|
| `base_model/text_encoder/` | **`66.73 GB`** | Qwen3-VL 32B BF16（14 分片） |
| `base_model/transformer_ref/` | **`66.28 GB`** | MiniMax-H3 Ref2VA BF16（14 分片） |
| `base_model/vae/` | `10.42 GB` | 原版 H3 VAE |
| `lora/` | `12.34 GB` | HyperFlow 8-step + LMS Sharp r64 + IC LoRA（rank 384，FP32） |
| `vae_fast/` | `6.47 GB` | Fast H3 VAE v2（24 层非因果解码器） |
| `latent_upsampler/` | `0.69 GB` | 3D-Conv 潜空间放大器（`up3`/`up4` 起点） |
| **仓库合计** | **`162.94 GB`** | 官方命令：`torchrun --nproc_per_node 8 infer.py`（FSDP + Ulysses CP） |

**单卡 2080Ti 22GB 可行性判决：❌ 原版 `infer.py` 无法直接加载运行**

1. **显存与内存硬超标**：`infer/infer.py` 在 `world == 1`（单卡）分支没有任何 CPU Offload、动态显存分页或量化加载逻辑，直接执行 `model.to(device).eval()`——仅 `transformer_ref` 合并 3 个 LoRA 后就需要 **>66 GB 单卡显存**（超出 2080Ti 22GB 达 3×），且 Stage 1 加载 `66.73 GB` BF16 `text_encoder` 也超出 64 GiB 物理内存可用空间（空闲约 46 GiB）。
2. **依赖与架构不匹配**：`infer/requirements.txt` 要求 `torch>=2.10`、未发布主干 `diffusers`（`0.40.0.dev0`）及 Hopper 专属 FlashAttention-3 `kernels`（不支持 Turing `sm_75`）。
3. **后续可行路径（未实测，留空待后续验证）**：若要在 2080Ti 22GB 上吃下 2K-IC 的 768p/1080p 精修能力，必须将其 3 个 LoRA 与 `latent_upsampler` 移植到 ComfyUI 的 `minimax_h3_ref2va_pruned_int8_convrot`（19.5 GB）+ 动态显存管线，并补齐参考视频行拼接（`anchor`）与 HyperFlow `endpoint_timesteps` 节点；768p / 1080p / 2K 精修耗时与画质数据在此之前均**明确留空（`—`）**。
