"""Local image generation service (Qwen-Image-2.1-Turbo via stable-diffusion.cpp).

The service owns no GPU while idle: each request stops the chat scheduler, runs
`sd-cli` as a short-lived subprocess, and lets the process exit to release VRAM.
See `docs/image-gen.md`.
"""

__version__ = "0.1.0"
