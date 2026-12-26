"""The offline builder and the validator, on synthetic decisions only."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from evaluator import loader
from evaluator.build_fixtures import build_artifacts, main, write_artifacts
from evaluator.fixture_generators import GENERATORS, ORIGINS

from tests.fixture_support import World
from tests.unit.test_evaluator_keys import CANARY, DECISIONS_FILE, MANIFEST, good_decisions
from tests.unit.test_fixture_e2e import SIM_DIR, decisions_dir

NEW = sorted(MANIFEST.new_development_ids)


def choices(letter: str) -> dict[str, str]:
    return dict.fromkeys(NEW, letter)


def test_the_builder_makes_one_artifact_per_new_development_scenario(tmp_path: Path) -> None:
    decisions = loader.load_development_decisions(decisions_dir(tmp_path, choices("A"), "dZ"))

    artifacts = build_artifacts(decisions)

    assert sorted(artifacts) == NEW == sorted(GENERATORS)
    assert {a["fixture_version"] for a in artifacts.values()} == {"dZ"}  # what the keys cite
    assert {a["scenario_id"] for a in artifacts.values()} == set(NEW)


def test_building_is_deterministic_and_follows_the_decision(tmp_path: Path) -> None:
    a1 = build_artifacts(loader.load_development_decisions(decisions_dir(tmp_path, choices("A"))))
    a2 = build_artifacts(loader.load_development_decisions(decisions_dir(tmp_path, choices("A"))))
    b = build_artifacts(loader.load_development_decisions(decisions_dir(tmp_path, choices("B"))))

    assert json.dumps(a1, sort_keys=True) == json.dumps(a2, sort_keys=True)
    assert all(json.dumps(a1[s], sort_keys=True) != json.dumps(b[s], sort_keys=True) for s in NEW)


def test_a_two_service_origin_that_disagrees_with_the_candidate_is_refused_by_the_generator() -> None:
    with pytest.raises(ValueError, match="origin_service"):
        GENERATORS["sx-n09"]("A", "d1", ORIGINS["B"])


def test_the_builder_needs_only_the_decisions_file(tmp_path: Path) -> None:
    directory = decisions_dir(tmp_path, choices("C"))
    assert sorted(p.name for p in directory.iterdir()) == [DECISIONS_FILE]  # no key file anywhere

    assert build_artifacts(loader.load_development_decisions(directory))


def test_the_cli_writes_artifacts_and_prints_ids_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = decisions_dir(tmp_path, {"sx-n02": "B", "sx-n04": "C", "sx-n07": "A", "sx-n09": "C"})
    out = tmp_path / "out"
    out.mkdir()

    assert main(["--dir", str(directory), "--out", str(out), "--require-frozen"]) == 0

    printed = capsys.readouterr().out
    assert printed.strip() == f"OK: wrote 4 fixture artifact(s): {', '.join(NEW)}"
    assert sorted(p.name for p in out.iterdir()) == [f"{s}.json" for s in NEW]


def test_the_cli_refuses_an_output_inside_the_repository_or_a_relative_one(tmp_path: Path, capsys) -> None:
    directory = decisions_dir(tmp_path, choices("A"))

    assert main(["--dir", str(directory), "--out", str(loader.REPO_ROOT / "docs")]) == 1
    assert main(["--dir", str(directory), "--out", "relative/out"]) == 1
    assert "INVALID" in capsys.readouterr().out
    assert not list((loader.REPO_ROOT / "docs").glob("sx-n*.json"))


def test_the_cli_refuses_a_target_that_is_a_symlink(tmp_path: Path, capsys) -> None:
    directory = decisions_dir(tmp_path, choices("A"))
    out, elsewhere = tmp_path / "out", tmp_path / "elsewhere.json"
    out.mkdir()
    elsewhere.write_text("untouched")
    (out / "sx-n02.json").symlink_to(elsewhere)

    assert main(["--dir", str(directory), "--out", str(out)]) == 1

    assert elsewhere.read_text() == "untouched"


def test_an_invalid_decisions_file_fails_without_printing_a_private_value(tmp_path: Path, capsys) -> None:
    directory = decisions_dir(tmp_path, choices("A"))
    data = good_decisions()
    data["decisions"][0]["realised_candidate"] = CANARY
    (directory / DECISIONS_FILE).write_text(json.dumps(data))
    out = tmp_path / "out"
    out.mkdir()

    assert main(["--dir", str(directory), "--out", str(out)]) == 1

    assert CANARY not in capsys.readouterr().out and list(out.iterdir()) == []


def test_write_artifacts_replaces_a_file_whole(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "sx-n02.json").write_text("old")

    write_artifacts({"sx-n02": {"a": 1}}, out)

    assert json.loads((out / "sx-n02.json").read_text()) == {"a": 1}
    assert not list(out.glob(".*tmp"))


def test_every_variant_passes_the_simulators_validator(tmp_path: Path) -> None:
    """The human-run validator, run as a separate process on each synthetic variant."""
    for letter in "ABC":
        out = tmp_path / f"fixtures-{letter}"
        out.mkdir()
        write_artifacts(
            build_artifacts(loader.load_development_decisions(decisions_dir(tmp_path, choices(letter), letter))), out
        )

        done = subprocess.run(
            [sys.executable, "-m", "app.fixture_validate", "--dir", str(out), "--expect", ",".join(NEW)],
            cwd=SIM_DIR,
            capture_output=True,
            text=True,
            timeout=120,
        )

        assert done.returncode == 0, done.stdout + done.stderr
        assert done.stdout.startswith("OK: 4 fixture")


def test_the_generators_pass_the_engine_schema_for_every_variant() -> None:
    for generator in GENERATORS.values():
        for letter in "ABC":
            World(generator(letter, "d1"))  # raises if the artifact is not valid


def test_a_pre_placed_temporary_link_cannot_be_written_through(tmp_path: Path) -> None:
    out, outside = tmp_path / "out", tmp_path / "outside.txt"
    out.mkdir()
    outside.write_text("untouched")
    for name in (".sx-n02.json.tmp", ".sx-n02.json.abc.tmp"):
        (out / name).symlink_to(outside)

    write_artifacts({"sx-n02": {"a": 1}}, out)

    assert outside.read_text() == "untouched"
    assert json.loads((out / "sx-n02.json").read_text()) == {"a": 1}
