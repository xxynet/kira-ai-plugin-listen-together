from pathlib import Path


def test_plugin_entry_uses_package_relative_imports():
    source = Path(__file__).resolve().parents[1] / "main.py"
    text = source.read_text(encoding="utf-8")
    assert "from .aura.manager import" in text
    assert "from aura.manager import" not in text
