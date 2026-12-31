"""Plugin logger with a fallback so unit tests can run outside KiraAI."""

from __future__ import annotations

import logging

try:
    from core.plugin import logger
except ImportError:  # pragma: no cover - used only when KiraAI is not installed
    logger = logging.getLogger("plugin.kira-ai-plugin-listen-together")
