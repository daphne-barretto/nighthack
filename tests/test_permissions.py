"""Risk classification: workspace-confined writes run unattended, escapes escalate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from atrium.agent.permissions import Risk, classify


def _shell(command: str) -> SimpleNamespace:
    return SimpleNamespace(full_command_text=command, commands=[command])


def test_redirect_inside_workspace_is_low(tmp_path: Path):
    cmd = f"cat > {tmp_path}/report.json << 'EOF'\n{{}}\nEOF"
    assessment = classify(_shell(cmd), workspace=tmp_path)
    assert assessment.risk is Risk.LOW


def test_redirect_outside_workspace_is_high(tmp_path: Path):
    cmd = "cat > /Users/someone/Desktop/out.json << 'EOF'\n{}\nEOF"
    assessment = classify(_shell(cmd), workspace=tmp_path)
    assert assessment.risk is Risk.HIGH


def test_redirect_to_dev_null_is_low(tmp_path: Path):
    assessment = classify(_shell("python plot.py > /dev/null 2>&1"), workspace=tmp_path)
    assert assessment.risk is Risk.LOW


def test_relative_redirect_is_low(tmp_path: Path):
    assessment = classify(_shell("python plot.py > chart.log"), workspace=tmp_path)
    assert assessment.risk is Risk.LOW


def test_sudo_is_always_high(tmp_path: Path):
    assessment = classify(_shell(f"sudo touch {tmp_path}/x"), workspace=tmp_path)
    assert assessment.risk is Risk.HIGH
