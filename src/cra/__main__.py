"""`python -m cra` 진입점 (훅·launchd가 가상환경 Python으로 직접 실행)."""

from cra.cli import app

app(prog_name="cra")
