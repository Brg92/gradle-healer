import importlib


def test_package_imports() -> None:
    for name in ("core", "tools", "analysis", "generation", "graph", "prompts"):
        importlib.import_module(f"gradle_healer.{name}")
