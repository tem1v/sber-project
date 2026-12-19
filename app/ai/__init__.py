"""AI/NLP-слой. Выбор экстрактора — через настройку EXTRACTOR."""

from collections.abc import Callable

from app.ai.schemas import AnalysisEnvelope, AnalysisResult, RunMeta

Extractor = Callable[[str], AnalysisResult]


def get_extractor(name: str) -> Extractor:
    if name == "rule_based":
        from app.ai.rule_based import extract

        return extract
    if name == "llm":
        # Модуль Участника 1: функция extract(text: str) -> AnalysisResult.
        from app.ai.extraction import extract

        return extract
    raise ValueError(f"Неизвестный экстрактор: {name}")


__all__ = ["AnalysisEnvelope", "AnalysisResult", "Extractor", "RunMeta", "get_extractor"]
