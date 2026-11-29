import json
import pytest
from mindie_profiler.__main__ import SUBCOMMANDS, main


def test_root_help_lists_all_commands(capsys):
    for flag in ("-h", "--help"):
        assert main([flag]) == 0
        out = capsys.readouterr().out
        for name in SUBCOMMANDS:
            assert name in out
        assert "memory" in SUBCOMMANDS
        assert "camodel" not in out


def test_unknown_command_exits_2_with_choices(capsys):
    assert main(["bogus"]) == 2
    err = capsys.readouterr().err
    assert "bogus" in err
    for name in SUBCOMMANDS:
        assert name in err


def test_option_first_dispatches_to_analyze(monkeypatch):
    seen = {}
    monkeypatch.setattr("mindie_profiler.__main__._run_analyze", lambda rest: seen.setdefault("rest", rest) and 0)
    assert main(["--root", "x"]) == 0
    assert seen["rest"] == ["--root", "x"]


def test_subcommand_help_still_routes(capsys):
    try:
        main(["analyze", "-h"])
    except SystemExit as exc:
        assert exc.code == 0
    assert "--root" in capsys.readouterr().out


def test_inspect_op_abi_and_aclgraph_cli_wiring(capsys, tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["inspect-op-abi", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "inspect-op-abi" in help_out

    assert main(["inspect-op-abi", "--op", "aclnnPagedAttention", "--cann-version", "8.0"]) == 0
    abi_card = json.loads(capsys.readouterr().out)
    assert abi_card["card"]["api"] == "aclnnPagedAttention"
    assert abi_card["identity"]["version_supported"] is True
    assert abi_card["identity"]["requested_version"] == "8.0"

    assert main(["aclgraph", "--tool", "aclgraph_launch_floor", "--args-json", "{}"]) == 2
    assert "retired" in capsys.readouterr().err

    assert main(["aclgraph", "launch-floor", "--mode", "full"]) == 0
    floor_out = capsys.readouterr().out.strip()
    assert len(floor_out.encode("utf-8")) <= 250
    floor_card = json.loads(floor_out)
    assert floor_card["ok"] == 1
    assert floor_card["r"] == "launch-floor"
    assert floor_card["mode"] == "full"


def test_version_consistency_matches_pyproject(capsys):
    from pathlib import Path
    import tomllib
    import mindie_profiler

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    expected = pyproject["project"]["version"]
    assert expected == "0.5.18"
    assert pyproject["project"]["dependencies"] == ["ijson>=3.2,<4"]
    assert mindie_profiler.__version__ == expected

    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"mindie-profiler {expected}"

    assert main(["version", "--json"]) == 0
    ver_payload = json.loads(capsys.readouterr().out)
    assert ver_payload["version"] == expected


def test_doctor_report_does_not_import_mindie_sim_into_sys_modules(tmp_path, monkeypatch):
    import sys
    from mindie_profiler.cli_advisor import doctor_report

    pkg = tmp_path / "mindie_sim"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise RuntimeError('doctor must never import mindie_sim')\n", encoding="utf-8")
    (pkg / "structure.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.delitem(sys.modules, "mindie_sim", raising=False)
    monkeypatch.delitem(sys.modules, "mindie_sim.structure", raising=False)
    monkeypatch.delitem(sys.modules, "mindie_sim.cohort_accuracy", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))

    report = doctor_report()
    bridge = report["mindie_sim_bridge"]
    assert bridge["installed"] is True
    assert bridge["structure_api_ready"] is True
    assert bridge["cohort_comparison_ready"] is False
    assert "mindie_sim" not in sys.modules
    assert "mindie_sim.structure" not in sys.modules


def test_readme_memory_weights_examples_use_positional_path():
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    for name in ("README.md", "README.en.md"):
        text = (repo_root / name).read_text(encoding="utf-8")
        assert "mindie-profiler memory weights --path" not in text
        assert "mindie-profiler memory weights /srv/models/qwen2.5-72b" in text
