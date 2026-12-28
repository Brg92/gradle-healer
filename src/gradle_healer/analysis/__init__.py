"""Static project ingestion and Kotlin source analysis."""

from gradle_healer.analysis.analyzer import analyze_target
from gradle_healer.analysis.ingestion import ingest_target

__all__ = ["analyze_target", "ingest_target"]
