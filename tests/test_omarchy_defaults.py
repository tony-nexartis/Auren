"""Tests for local Superwhisper dictation backend selection."""

from auren import ears


def test_ears_backend_resolution(monkeypatch):
    monkeypatch.setattr(ears, "secret", lambda _k: "")
    monkeypatch.setattr(ears, "omarchy_default_dictation", lambda: "superwhisper")
    monkeypatch.setattr(ears.shutil, "which", lambda cmd: "/usr/local/bin/superwhisper" if cmd == "superwhisper" else None)

    assert ears.resolve_ears_backend("auto") == "superwhisper"
    assert ears.resolve_ears_backend("omarchy") == "superwhisper"
    assert ears.resolve_ears_backend("assemblyai") == "assemblyai"

    monkeypatch.setattr(ears, "secret", lambda _k: "test-key")
    assert ears.resolve_ears_backend("auto") == "assemblyai"
    assert ears.resolve_ears_backend("omarchy") == "superwhisper"
    assert ears.resolve_ears_backend("superwhisper") == "superwhisper"
