"""
Test script to verify STT configuration
"""

import asyncio
import os
import sys
from pathlib import Path

# Add project root to path
repo_root = Path(__file__).parent
sys.path.insert(0, str(repo_root))

import yaml


def load_config():
    """Load runtime configuration"""
    cfg_path = repo_root / "configs" / "runtime.yaml"
    with cfg_path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def check_stt_config(cfg):
    """Check STT configuration"""
    stt_cfg = cfg.get("input_stt", {})

    print("=" * 60)
    print("STT Configuration Check")
    print("=" * 60)

    # Check if STT is enabled
    enabled = stt_cfg.get("enabled", False)
    print(f"STT Enabled: {enabled}")

    if not enabled:
        print("STT is disabled in config. Set input_stt.enabled: true to enable.")
        return False

    # Check API key
    api_key = stt_cfg.get("api_key", "").strip()
    api_key_env = stt_cfg.get("api_key_env", "ASSEMBLY_API_KEY").strip()
    env_key = os.getenv(api_key_env)

    print(f"Direct API Key in config: {'Yes (hidden)' if api_key else 'No'}")
    print(f"API Key Environment Variable: {api_key_env}")
    print(f"Environment Variable Set: {'Yes' if env_key else 'No'}")

    if not api_key and not env_key:
        print("ERROR: No API key found! Set ASSEMBLY_API_KEY environment variable.")
        return False

    # Check FFmpeg
    ffmpeg_bin = stt_cfg.get("ffmpeg_bin", "ffmpeg").strip()
    capture_backend = stt_cfg.get("capture_backend", "ffmpeg_dshow").strip()

    print(f"\nFFmpeg Binary: {ffmpeg_bin}")
    print(f"Capture Backend: {capture_backend}")
    print(f"Microphone Device: {stt_cfg.get('ffmpeg_input_device', 'Not configured')}")
    print(f"Sample Rate: {stt_cfg.get('sample_rate', 16000)} Hz")

    # Test FFmpeg availability
    import subprocess

    try:
        result = subprocess.run(
            [ffmpeg_bin, "-version"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            version_line = result.stdout.split("\n")[0]
            print(f"FFmpeg: Available ({version_line})")
        else:
            print(f"FFmpeg: Not available (exit code {result.returncode})")
            return False
    except Exception as e:
        print(f"FFmpeg: Error - {e}")
        return False

    # Check microphone device
    if capture_backend == "ffmpeg_dshow":
        device = stt_cfg.get("ffmpeg_input_device", "").strip()
        if not device:
            print("WARNING: No microphone device configured")
        else:
            print(f"Microphone: {device}")

    print("\n" + "=" * 60)
    print("Configuration Summary")
    print("=" * 60)

    all_good = True
    if not env_key and not api_key:
        print("Missing API key")
        all_good = False

    if not ffmpeg_bin:
        print("Missing FFmpeg binary")
        all_good = False

    if all_good:
        print("STT configuration looks good!")
        return True
    else:
        print("STT configuration has issues. Please fix above errors.")
        return False


def main():
    cfg = load_config()
    success = check_stt_config(cfg)

    if success:
        print("\nTo start Dexter with STT enabled, run:")
        print(f"  python -m app.main")
        print("\nThe STT worker will start listening automatically.")
    else:
        print("\nPlease fix the configuration issues before starting.")

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
