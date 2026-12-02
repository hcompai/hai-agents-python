"""A release bumps every version stamp together and refuses specs that prod or the pinned runtime cannot serve."""

import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
bump_version = runpy.run_path(str(ROOT / "scripts" / "bump_version.py"))
check_release = runpy.run_path(str(ROOT / "scripts" / "check_release.py"))


def _copy_stamped_files(root: Path) -> None:
    for relative in bump_version["STAMPS"]:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, root / relative)


def test_bump_moves_every_stamp_to_the_next_patch(tmp_path):
    _copy_stamped_files(tmp_path)
    major, minor, patch = bump_version["current"](tmp_path).split(".")

    new = bump_version["bump"](tmp_path)

    assert new == f"{major}.{minor}.{int(patch) + 1}"
    for relative, patterns in bump_version["STAMPS"].items():
        text = (tmp_path / relative).read_text()
        assert all([stamp for _, stamp, _ in pattern.findall(text)] == [new] for pattern in patterns), relative


def test_bump_writes_nothing_when_a_stamp_is_out_of_step(tmp_path):
    _copy_stamped_files(tmp_path)
    wrapper = tmp_path / "src/hai_agents/core/client_wrapper.py"
    wrapper.write_text(wrapper.read_text().replace('"X-HCompany-Client-Version": "', '"X-HCompany-Client-Version": "9'))
    before = {relative: (tmp_path / relative).read_text() for relative in bump_version["STAMPS"]}

    with pytest.raises(SystemExit):
        bump_version["bump"](tmp_path)

    assert {relative: (tmp_path / relative).read_text() for relative in bump_version["STAMPS"]} == before


def test_minor_release_updates_every_stamp(tmp_path):
    _copy_stamped_files(tmp_path)
    major, minor, _ = map(int, bump_version["current"](tmp_path).split("."))
    target = f"{major}.{minor + 1}.0"

    assert bump_version["bump"](tmp_path, target) == target
    for relative, patterns in bump_version["STAMPS"].items():
        assert all(
            [stamp for _, stamp, _ in pattern.findall((tmp_path / relative).read_text())] == [target]
            for pattern in patterns
        ), relative


@pytest.mark.parametrize("target", ["nope", "1.8", "0.0.0"])
def test_invalid_release_target_writes_nothing(tmp_path, target):
    _copy_stamped_files(tmp_path)
    before = {relative: (tmp_path / relative).read_text() for relative in bump_version["STAMPS"]}

    with pytest.raises(SystemExit, match="release version must"):
        bump_version["bump"](tmp_path, target)

    assert {relative: (tmp_path / relative).read_text() for relative in bump_version["STAMPS"]} == before


def test_later_merges_keep_the_staged_minor_until_it_releases(tmp_path):
    _copy_stamped_files(tmp_path)
    config = "-c user.name=t -c user.email=t@t -c commit.gpgsign=false".split()

    def git(*args):
        subprocess.run(["git", *config, *args], cwd=tmp_path, check=True, capture_output=True)

    old = bump_version["current"](tmp_path)
    major, minor, _ = map(int, old.split("."))
    target = f"{major}.{minor + 1}.0"
    git("init", "-q")
    bump_version["bump"](tmp_path, target)
    git("add", ".")
    git("commit", "-qm", "stage minor")
    git("update-ref", "refs/remotes/origin/release/next", "HEAD")
    _copy_stamped_files(tmp_path)

    assert bump_version["bump"](tmp_path) == target
    # Once that version is on main, the stale release branch must not repeat it.
    assert bump_version["bump"](tmp_path) == f"{major}.{minor + 1}.1"


def test_only_changes_to_the_wheel_call_for_a_release(tmp_path):
    config = "-c user.name=t -c user.email=t@t -c commit.gpgsign=false -c tag.gpgsign=false".split()

    def git(*args: str) -> None:
        subprocess.run(["git", *config, *args], cwd=tmp_path, check=True, capture_output=True)

    def commit(dependency: str, dev_dependency: str) -> None:
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\ndependencies = ["{dependency}"]\n\n[dependency-groups]\ndev = ["{dev_dependency}"]\n'
        )
        git("add", ".")
        git("commit", "-qm", "change")

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "module.py").write_text("")
    git("init", "-q")
    commit("httpx>=0.27", "pytest>=9")
    git("tag", "v1.0.0")

    commit("httpx>=0.27", "pytest>=9.1")
    assert bump_version["shipped_changed"]("v1.0.0", tmp_path) is False

    commit("httpx>=0.28", "pytest>=9.1")
    assert bump_version["shipped_changed"]("v1.0.0", tmp_path) is True


def _spec(paths: dict, schemas: dict | None = None) -> dict:
    return {"paths": paths, "components": {"schemas": schemas or {}}}


def _post(schema: dict) -> dict:
    return {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}


def test_operations_prod_does_not_serve_block_the_release():
    sdk = _spec({"/api/v2/agents": {"get": {}}, "/api/v2/agents/{name}/restore": {"post": {}}})
    prod = _spec({"/api/v2/agents": {"get": {}}})

    assert check_release["missing_operations"](sdk, prod) == ["POST /api/v2/agents/{name}/restore"]


def test_session_fields_the_runtime_does_not_accept_block_the_release():
    environment = {
        "properties": {"kind": {"type": "string"}, "settle_s": {"type": "number"}, "host": {"type": "string"}}
    }
    agent = {
        "properties": {
            "environments": {
                "type": "array",
                "items": {"oneOf": [{"type": "string"}, {"$ref": "#/components/schemas/Env"}]},
            },
            "subagents": {"type": "array", "items": {"$ref": "#/components/schemas/Agent"}},
        }
    }
    session = {"properties": {"agent": {"anyOf": [{"type": "string"}, {"$ref": "#/components/schemas/Agent"}]}}}
    sdk = _spec(
        {"/api/v2/sessions": _post(session), "/api/v2/environments": _post({"$ref": "#/components/schemas/Env"})},
        {"Agent": agent, "Env": environment},
    )
    old_environment = {"properties": {"kind": {"type": "string"}}}
    runtime = _spec(
        {"/api/v2/sessions": _post(session), "/api/v2/environments": _post({"$ref": "#/components/schemas/Env"})},
        {"Agent": agent, "Env": old_environment},
    )

    assert check_release["unaccepted_session_fields"](sdk, runtime) == [
        "POST /api/v2/sessions: agent.environments[].settle_s",
    ]
