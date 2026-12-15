"""Command line smoke tests. Everything here runs offline. Written by Roman Baranov."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from arb_radar import __version__
from arb_radar.cli import build_parser, free_port, main


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_parser_knows_every_command() -> None:
    parser = build_parser()
    for argv in (["scan", "--chain", "base", "--dex", "Uniswap V3", "--no-cex"],
                 ["serve", "--demo", "--port", "0"], ["record", "--minutes", "1"],
                 ["report", "--demo"], ["replay", "x.json.gz"], ["dexes", "--offline"],
                 ["export-demo", "site"]):
        assert parser.parse_args(argv).command == argv[0]


def test_no_trading_or_key_options_exist() -> None:
    """The tool is read-only. Its interface must not grow a way to act."""
    text = build_parser().format_help().lower()
    for sub in ("scan", "serve", "record"):
        with pytest.raises(SystemExit):
            build_parser().parse_args([sub, "--private-key", "x"])
    for word in ("api-key", "secret", "wallet", "execute", "trade"):
        assert word not in text


def test_report_demo_runs_offline(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["report", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Recorded frames" in out and "Exchange order books" in out
    assert "ethereum" in out


def test_replay_demo_runs_the_detectors_offline(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["replay", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Replay of recorded RPC answers" in out and "order book events replayed" in out


def test_report_without_a_database_explains_itself(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["report", "--db", str(tmp_path / "missing.sqlite")])
    assert "record" in str(exit_info.value)


def test_dexes_offline_lists_the_registry(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["dexes", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "Uniswap V3" in out and "ethereum" in out


def test_unknown_chain_is_rejected() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["scan", "--chain", "solana", "--blocks", "1"])
    assert "unknown chain" in str(exit_info.value)


def test_export_demo_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "site"
    assert main(["export-demo", str(out)]) == 0
    assert json.loads((out / "demo.json").read_text(encoding="utf-8"))["frames"]
    assert "wrote" in capsys.readouterr().out


def test_free_port_avoids_a_busy_port() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        taken = busy.getsockname()[1]
        other = free_port(taken)
        assert other != taken and other > 0
