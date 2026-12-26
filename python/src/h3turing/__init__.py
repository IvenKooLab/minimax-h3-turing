"""h3-turing: field-tested toolkit for MiniMax H3 on Turing (sm_75) GPUs.

Codifies the optimization experience documented in the handbook:
https://github.com/IvenKooLab/minimax-h3-turing

Zero runtime dependencies - stdlib only, like the ComfyUI ecosystem itself.
"""

__version__ = "0.1.1"

from .tiers import TIERS, Tier, get
from .workflows import (
    inspect_graph,
    load,
    render,
    set_image,
    set_output_prefix,
    set_prompt,
    set_seed,
    set_video_size,
)

__all__ = [
    "TIERS",
    "Tier",
    "get",
    "inspect_graph",
    "load",
    "render",
    "set_image",
    "set_output_prefix",
    "set_prompt",
    "set_seed",
    "set_video_size",
    "__version__",
]
