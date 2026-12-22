"""Edit Engine: light, script-aware edits for the rendered Shorts. EDIT_ENGINE=off turns it off."""

import os


def enabled() -> bool:
    return os.getenv("EDIT_ENGINE", "on").strip().lower() not in ("off", "0", "false", "no")
