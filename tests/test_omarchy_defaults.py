"""Tests for Omarchy OS desktop tools and macOS tool hiding."""

from auren import integrations
from auren.hands import desktop


def test_omarchy_theme_tool(monkeypatch):
    import pytest

    calls = []

    def fake_sh(cmd, timeout=10, check=True):
        calls.append(cmd)
        if cmd[:3] == ["omarchy", "theme", "current"]:
            return "Tokyo Night\n"
        if cmd[:4] == ["omarchy", "theme", "bg", "current"]:
            return "/home/u/.config/omarchy/current/background/tokyo.jpg\n"
        if cmd[:3] == ["omarchy", "theme", "list"]:
            return "Tokyo Night\nCatppuccin Latte\nEverforest\n"
        return ""

    monkeypatch.setattr(desktop, "sh", fake_sh)

    assert desktop.omarchy_theme("current") == "theme: Tokyo Night (background: tokyo.jpg)"
    assert "Catppuccin Latte" in desktop.omarchy_theme("list")
    assert desktop.omarchy_theme("set", "catppuccin latte") == "theme set to Catppuccin Latte"
    assert calls[-1] == ["omarchy", "theme", "set", "Catppuccin Latte"]
    assert "tokyo.jpg" in desktop.omarchy_theme("next_bg")
    assert desktop.system_info("theme") == "theme: Tokyo Night (background: tokyo.jpg)"

    with pytest.raises(desktop.DesktopError, match="no theme matching"):
        desktop.omarchy_theme("set", "nonexistent")


def test_omarchy_power_and_ui_and_defaults_tools(monkeypatch, tmp_path):
    import pytest

    calls = []

    def fake_sh(cmd, timeout=10, check=True):
        calls.append(cmd)
        if cmd == ["omarchy", "powerprofiles", "list", "--active-state"]:
            return "power-saver\t0\nbalanced\t1\n"
        if cmd == ["omarchy", "bar", "position"]:
            return "left\n"
        if cmd == ["omarchy", "bar", "background"]:
            return "opaque\n"
        if cmd == ["omarchy", "dock", "position"]:
            return "bottom\n"
        if cmd == ["omarchy", "dock", "visibility"]:
            return "hidden\n"
        if cmd == ["omarchy", "version"]:
            return "4.6.0\n"
        if cmd == ["omarchy", "theme", "current"]:
            return "Tokyo Night\n"
        return ""

    monkeypatch.setattr(desktop, "sh", fake_sh)
    monkeypatch.setattr(desktop, "HOME", tmp_path)
    (tmp_path / ".config/omarchy/defaults").mkdir(parents=True)
    (tmp_path / ".config/omarchy/defaults/agent").write_text("agy\n")
    (tmp_path / ".config/omarchy/defaults/dictation").write_text("superwhisper\n")

    class _FakeProfile:
        def static(self):
            return {"defaults": {"browser": "google-chrome", "terminal": "ghostty", "editor": "nvim"}}

    monkeypatch.setattr(desktop, "Profile", _FakeProfile)

    assert "balanced" in desktop.omarchy_power("")
    assert desktop.omarchy_power("power saver") == "power profile set to power-saver"
    assert calls[-1] == ["omarchy", "powerprofiles", "set", "autodetect", "power-saver"]
    with pytest.raises(desktop.DesktopError, match="isn't available"):
        desktop.omarchy_power("performance")

    assert desktop.omarchy_ui("bar", "status") == "bar: position left, background opaque"
    assert desktop.omarchy_ui("bar", "position", "top") == "bar moved to top"
    assert desktop.omarchy_ui("dock", "status") == "dock: position bottom, visibility hidden"
    assert desktop.omarchy_ui("dock", "visibility", "always") == "dock visibility set to always"
    assert desktop.omarchy_ui("dock", "pin", "folio") == "pinned folio on the dock"

    defs = desktop.omarchy_defaults()
    assert "Omarchy 4.6.0" in defs and "agent agy" in defs and "dictation superwhisper" in defs
    assert "balanced" in desktop.system_info("power profile")
    assert "screensaver" in desktop.TOGGLES


def test_macos_hides_omarchy_only_tools(monkeypatch):
    monkeypatch.setattr(integrations.sys, "platform", "darwin")
    monkeypatch.setattr(integrations, "offered", lambda _name: True)
    hidden = integrations.hidden_tools()
    assert {"omarchy_theme", "omarchy_power", "omarchy_ui", "omarchy_defaults"}.issubset(hidden)
    assert "start_agent" not in hidden
