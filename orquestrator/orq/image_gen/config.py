from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home()


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    return Path(os.path.expanduser(raw)) if raw else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    state_dir: Path
    images_dir: Path
    model_dir: Path
    sd_cli: Path
    ld_library_path: str
    scheduler_url: str
    gpu: str
    required_free_mib: int
    free_timeout_s: float
    stop_timeout_s: float
    generation_timeout_s: float
    queue_timeout_s: float
    allow_stop: bool
    wait_inflight_s: float
    default_steps: int
    default_width: int
    default_height: int
    max_pixels: int
    vae_tiling: bool
    extra_args: str
    token: str

    @classmethod
    def from_env(cls) -> "Settings":
        state_dir = _env_path(
            "ORQ_IMAGE_STATE_DIR", HOME / ".local/state/orquestrator/images"
        )
        images_dir = _env_path("ORQ_IMAGE_DIR", state_dir)
        model_dir = _env_path(
            "ORQ_IMAGE_MODEL_DIR", HOME / "strata/models/Qwen-Image-2.1-Turbo"
        )
        sd_cli = _env_path(
            "ORQ_IMAGE_SD_CLI",
            HOME
            / "strata/tools/sd-cpp"
            / "sd-master-982-0518b34-u27b9ddc-bin-Linux-Ubuntu-22.04-x86_64-cuda13"
            / "sd-cli",
        )
        return cls(
            host=os.environ.get("ORQ_IMAGE_HOST", "127.0.0.1"),
            port=_env_int("ORQ_IMAGE_PORT", 8792),
            state_dir=state_dir,
            images_dir=images_dir,
            model_dir=model_dir,
            sd_cli=sd_cli,
            ld_library_path=os.environ.get(
                "ORQ_IMAGE_LD_LIBRARY_PATH",
                str(HOME / "strata/tools/sd-cpp/cuda13-libs"),
            ),
            scheduler_url=os.environ.get(
                "ORQ_IMAGE_SCHEDULER", "http://127.0.0.1:8080"
            ).rstrip("/"),
            gpu=os.environ.get("ORQ_IMAGE_GPU", "auto").strip() or "auto",
            required_free_mib=_env_int("ORQ_IMAGE_REQUIRED_FREE_MIB", 11400),
            free_timeout_s=_env_float("ORQ_IMAGE_FREE_TIMEOUT_S", 90),
            stop_timeout_s=_env_float("ORQ_IMAGE_STOP_TIMEOUT_S", 120),
            generation_timeout_s=_env_float("ORQ_IMAGE_GENERATION_TIMEOUT_S", 600),
            queue_timeout_s=_env_float("ORQ_IMAGE_QUEUE_TIMEOUT_S", 900),
            allow_stop=os.environ.get("ORQ_IMAGE_ALLOW_STOP", "1").lower()
            not in ("0", "false", "no"),
            wait_inflight_s=_env_float("ORQ_IMAGE_WAIT_INFLIGHT_S", 0),
            default_steps=_env_int("ORQ_IMAGE_STEPS", 8),
            default_width=_env_int("ORQ_IMAGE_WIDTH", 1024),
            default_height=_env_int("ORQ_IMAGE_HEIGHT", 1024),
            max_pixels=_env_int("ORQ_IMAGE_MAX_PIXELS", 2048 * 2048),
            vae_tiling=os.environ.get("ORQ_IMAGE_VAE_TILING", "0").lower()
            in ("1", "true", "yes"),
            extra_args=os.environ.get("ORQ_IMAGE_EXTRA_ARGS", ""),
            token=os.environ.get("ORQ_IMAGE_TOKEN", ""),
        )

    @property
    def diffusion_model(self) -> Path:
        return self.model_dir / "qwen-image-2.1-turbo-Q4_K_M.gguf"

    @property
    def text_encoder(self) -> Path:
        return self.model_dir / "Qwen3-VL-8B-Instruct-UD-Q4_K_XL.gguf"

    @property
    def vae(self) -> Path:
        # `hf download ... --local-dir vae_models` keeps the repo path `vae/...`.
        candidates = [
            self.model_dir / "vae_models/vae/qwen_image_2.1_vae_bf16.safetensors",
            self.model_dir / "vae/qwen_image_2.1_vae_bf16.safetensors",
            self.model_dir / "qwen_image_2.1_vae_bf16.safetensors",
        ]
        for path in candidates:
            if path.exists():
                return path
        return candidates[0]

    def missing_files(self) -> list[Path]:
        missing = [
            p
            for p in (self.sd_cli, self.diffusion_model, self.text_encoder, self.vae)
            if not p.exists()
        ]
        return missing


settings = Settings.from_env()
