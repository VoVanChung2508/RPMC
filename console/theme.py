from __future__ import annotations

import platform


class CyberpunkTheme:
    BG = "#0B1020"
    PANEL = "#111827"
    PANEL_BG = "#111827"
    PANEL_ALT = "#1E293B"
    PANEL_BORDER = "#1E293B"
    CYAN = "#22D3EE"
    MAGENTA = "#F472B6"
    PURPLE = "#A855F7"
    GREEN = "#34D399"
    YELLOW = "#FBBF24"
    RED = "#F87171"
    TEXT = "#E2E8F0"
    TEXT_WHITE = "#FFFFFF"
    MUTED = "#94A3B8"
    TEXT_MUTED = "#94A3B8"
    FONT = "Segoe UI" if platform.system() == "Windows" else ("SF Pro" if platform.system() == "Darwin" else "DejaVu Sans")
