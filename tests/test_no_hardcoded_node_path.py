"""The browser tests and the Playwright configs find `node` on the machine they run on (`shutil.which('node')`,
`process.execPath`): none names a Windows install path (found by the first Compose end-to-end run on Linux)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_windows_node_path_in_the_browser_tests_or_playwright_configs() -> None:
    files = [*(ROOT / "tests_e2e").rglob("*.py"), *(ROOT / "ui").glob("*.playwright.config.ts")]
    assert files
    offenders = [str(f.relative_to(ROOT)) for f in files if "Program Files" in f.read_text(encoding="utf-8")
                 or "node.exe" in f.read_text(encoding="utf-8")]
    assert offenders == []
