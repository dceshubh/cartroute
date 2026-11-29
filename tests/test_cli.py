from cartroute.cli import main
from conftest import DEMO_WORLD


def test_cli_plan_and_verify(capsys, monkeypatch):
    monkeypatch.chdir(DEMO_WORLD.parents[1])
    assert main(["plan", "--list", "weekly-basics", "--date", "2026-11-29", "--verify"]) == 0
    out = capsys.readouterr().out
    assert "SYNTHETIC" in out and "Stop 1" in out and "Independent brute-force optimum" in out
    assert main(["verify", "--date", "2026-11-29"]) == 0
    assert "MISMATCH" not in capsys.readouterr().out


def test_cli_demo_chat(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(DEMO_WORLD.parents[1])
    assert main(["demo-chat", "--state-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "intent=log_items" in out and "intent=plan_trip" in out
    assert "running list = ['milk', 'eggs', 'bread', 'bananas', 'paneer']" in out


def test_cli_reports_data_errors_cleanly(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(DEMO_WORLD.parents[1])
    assert main(["plan", "--list", "x", "--world", str(tmp_path)]) == 1
    assert "missing file" in capsys.readouterr().err


def test_cli_lists(capsys, monkeypatch):
    monkeypatch.chdir(DEMO_WORLD.parents[1])
    assert main(["lists"]) == 0
    assert "big-monthly-stockup" in capsys.readouterr().out
