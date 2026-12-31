from pathlib import Path


def test_installer_delegates_previous_and_explicit_directories_to_inno():
    script = (Path(__file__).resolve().parents[2] / "packaging" / "tsp.iss").read_text(encoding="utf-8")
    assert "UsePreviousAppDir=yes" in script
    assert "DefaultDirName={code:GetDefaultInstallDir}" in script
    assert "WizardForm.DirEdit.Text :=" not in script
    assert 'Excludes: "\\data,\\data\\*"' in script
    assert "AppId={{B7F4C9E2-3A51-4D8E-9C60-5E8A2F1D7B43}" in script


def test_upgrade_refreshes_only_tsp_runtime_metadata():
    script = (Path(__file__).resolve().parents[2] / "packaging" / "tsp.iss").read_text(encoding="utf-8")
    section = script.split("[InstallDelete]", 1)[1].split("\n[", 1)[0]
    rules = [line.strip() for line in section.splitlines() if line.strip() and not line.lstrip().startswith(";")]
    assert rules == [r'Type: filesandordirs; Name: "{app}\_internal\*.dist-info"; Check: IsTspUpgrade']
    assert r"FileExists(ExpandConstant('{app}\{#MyAppExeName}'))" in script
    assert r"FileExists(ExpandConstant('{app}\_internal\app\upgrade_manifest.json'))" in script
