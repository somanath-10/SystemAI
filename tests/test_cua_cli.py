from unittest.mock import AsyncMock, call

import pytest

from systemai.execution.cua_cli import CuaCLIClient, CuaCLIConfig, _parse_json_output


def test_parse_json_output_accepts_direct_json():
    assert _parse_json_output('{"effect":"confirmed"}') == {"effect": "confirmed"}


def test_parse_json_output_accepts_diagnostic_prefix():
    value = _parse_json_output('diagnostic line\n{"effect":"unverifiable","verified":false}\n')
    assert value["effect"] == "unverifiable"
    assert value["verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("daemon_running", [True, False])
async def test_status_checks_the_configured_daemon(tmp_path, monkeypatch, daemon_running):
    binary = tmp_path / "cua-driver"
    binary.touch()
    socket = str(tmp_path / "driver.sock")
    client = CuaCLIClient(CuaCLIConfig(binary=str(binary), socket_path=socket))
    run = AsyncMock(side_effect=[
        ("cua-driver 0.70.2", 0, ""),
        ("Running", int(not daemon_running), ""),
        ('{"accessibility": true, "screen_recording": false}', 0, ""),
    ])
    monkeypatch.setattr(client, "_run", run)

    status = await client.status()

    assert status.available is daemon_running
    assert run.await_args_list[:2] == [
        call([str(binary), "--version"], raise_timeout=False),
        call([str(binary), "status", "--socket", socket], raise_timeout=False),
    ]
    if daemon_running:
        assert run.await_args_list[2:] == [call([str(binary), "call", "check_permissions", "{}", "--socket", socket])]
        assert status.permissions.accessibility is True
        assert status.permissions.screen_recording is False
    else:
        assert run.await_count == 2
        assert status.permissions is None
