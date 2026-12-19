"""Совместимость с кодом Участника 1.

Единый объект настроек живёт в ``app.core.config``; этот модуль — тонкая
прослойка, чтобы не держать два разных ``Settings`` в одном репозитории.
"""

from app.core.config import DataSourceKind, LLMProvider, Settings, get_settings

__all__ = ["DataSourceKind", "LLMProvider", "Settings", "get_settings"]
