from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]


def test_windows_packaging_script_has_utf8_bom_for_powershell_51():
    script = ROOT / "scripts" / "package_windows.ps1"

    assert script.read_bytes().startswith(b"\xef\xbb\xbf")


def test_windows_packaging_builds_clean_zip_with_runtime_and_without_local_data_or_keys():
    spec = (ROOT / "hospital-marketing.spec").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "package_windows.ps1").read_text(encoding="utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert project["project"]["version"] == "0.3.1"
    assert "mock" not in project["project"]["description"].casefold()
    assert "copy_metadata(\"hospital-marketing-mvp\")" in spec
    for forbidden in (".env", "settings.json", "demo-output", "data/source", "fixtures"):
        assert forbidden not in spec
    assert '"_internal"' in script
    assert "Compress-Archive" in script
    assert "marketing_dashboard-v$Version-win64.zip" in script
    assert ".env" in script and "settings.json" in script and "app.db" in script
