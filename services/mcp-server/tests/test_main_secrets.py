"""The MCP server refuses to start with the secrets of other services (ADR 107)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from xomtra_mcp import __main__ as entry


def test_refuses_to_start_when_another_services_secrets_are_readable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(entry, "readable_foreign_files", lambda: [Path("/secrets/admin.env")])
    started = []
    monkeypatch.setattr(entry, "create_server", lambda *a, **k: started.append(a))
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    assert started == []
    assert "admin.env" in capsys.readouterr().err


def test_starts_when_only_its_own_secrets_are_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    class Server:
        def run(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    server = Server()
    monkeypatch.setattr(entry, "readable_foreign_files", lambda: [])
    settings = SimpleNamespace(log_level="info", host="127.0.0.1", port=8000)
    monkeypatch.setattr(entry, "Settings", lambda: settings)
    monkeypatch.setattr(entry, "build_data", lambda settings: None)
    monkeypatch.setattr(entry, "create_server", lambda *a, **k: server)
    entry.main()
    assert server.kwargs["transport"] == "http"
