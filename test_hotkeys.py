"""
Test script to verify hotkey functionality
"""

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


def check_hotkey_config(cfg):
    """Check hotkey configuration"""
    hotkey_cfg = cfg.get("hotkeys", {})

    print("=" * 60)
    print("Hotkey Configuration Check")
    print("=" * 60)

    enabled = hotkey_cfg.get("enabled", False)
    print(f"Hotkeys Enabled: {enabled}")

    if not enabled:
        print("Hotkeys are disabled in config. Set hotkeys.enabled: true to enable.")
        return False

    cancel_key = hotkey_cfg.get("cancel_auto_send_key", "any")
    print(f"\nCancel Auto-Send Key: {cancel_key}")
    print(f"  - Press ANY key to cancel auto-send (keep text in buffer)")
    print(f"  - Text will not be sent to Dexter")
    print(f"  - You can continue speaking to add more text")

    mute_keys = hotkey_cfg.get("mute_tts_hotkeys", ["m", "M"])
    print(f"\nMute TTS Keys: {mute_keys}")
    print(f"  - Press 'M' to toggle Dexter's voice mute")
    print(f"  - When muted, Dexter will not speak aloud")
    print(f"  - Press 'M' again to unmute")

    print("\n" + "=" * 60)
    print("Usage Instructions")
    print("=" * 60)
    print("\n1. Start Dexter with: python -m app.main")
    print("2. Speak to microphone - text appears in chat buffer")
    print("3. Auto-send triggers after 5 seconds of silence")
    print("4. Press ANY key before timeout to cancel auto-send")
    print("5. Press 'M' to mute/unmute Dexter's voice")
    print("\nNote: Press Ctrl+C to exit")

    return True


def main():
    cfg = load_config()
    success = check_hotkey_config(cfg)

    if success:
        print("\nHotkey system configured and ready!")
    else:
        print("\nPlease enable hotkeys in configuration.")

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
