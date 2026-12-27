"""The guard against a real git checkout.

test_freeze.py exercises check() with injected facts. These tests build a
frozen, tagged repository and drive `awa run` end to end, so they also cover
what collect_source_facts() can and cannot see. Each case is one way a run
could start from a protocol other than the frozen one. No network: the model
client is scripted.
"""
import json
import os
import shutil
import subprocess

import pytest
import yaml

import awa.cli as cli
from awa.cli import main

from conftest import ROOT, ScriptedClient

TAG = "pilot-protocol-v0.1.0"
BACKEND = "openai-gpt-5.6-terra"
RUN = ["run", "--backend", BACKEND, "--condition", "C0-narrative", "--scenario", "dependency-update"]
GIT_ENV = {
    "GIT_AUTHOR_NAME": "probe", "GIT_AUTHOR_EMAIL": "probe@example.invalid",
    "GIT_COMMITTER_NAME": "probe", "GIT_COMMITTER_EMAIL": "probe@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


# ── fixtures ────────────────────────────────────────────────────────────────

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def _freeze_api_backend(repo):
    path = repo / "protocol" / "freeze.yaml"
    doc = yaml.safe_load(path.read_text())
    fz = doc["protocol_freeze"]
    fz["frozen"], fz["frozen_at"] = True, "2026-10-16"
    fz["backends"][BACKEND].update(temperature_behavior="accepted", terms_reviewed_at="2026-09-26",
                                   redistributable=False, attested_by="fixture", terms_basis=["fixture"])
    fz["backends"]["mlx-qwen3-8b"].update(
        repo_id="mlx-community/Qwen3-8B-4bit", revision="a" * 40, artifact_path="/fixture/snapshot",
        mlx_version="1", mlx_lm_version="1", macos_version="1", python_version="3.12",
        licence_reviewed_at="2026-09-26", temperature_behavior="accepted",
        redistributable=False, attested_by="test only")
    manifest = repo / "research.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["models"]["backends"][BACKEND]["licensing"]["redistributable"] = False
    data["models"]["backends"]["mlx-qwen3-8b"]["licensing"]["redistributable"] = False
    manifest.write_text(yaml.safe_dump(data, sort_keys=False))
    from awa import preflight
    from awa.models.base import sha256_hex
    for name, entry in fz["backends"].items():
        b = data["models"]["backends"][name]
        record = dict(schema_version=2, kind="capability-preflight", not_a_trial=True,
                      provider=b["provider"], model_requested=b["model"], model_resolved="fixture",
                      status=200, failure=None, request={"temperature": 0.0},
                      temperature_behavior="accepted", started_at="2026-09-27T00:00:00Z")
        probe = preflight.write(record, repo, name)
        entry["preflight_sha256"] = sha256_hex(probe.read_bytes())
    path.write_text(yaml.safe_dump(doc, sort_keys=False))


@pytest.fixture
def clients(monkeypatch):
    """Every scripted client `awa run` creates; the guard must refuse before any."""
    made = []
    def make_client(backend):
        made.append(ScriptedClient(["s1", "state", "s2"] * 10))
        return made[-1]
    monkeypatch.setattr(cli, "make_client", make_client)
    return made


@pytest.fixture
def repo(tmp_path, clients):
    """A frozen checkout at an annotated protocol tag."""
    r = tmp_path / "repo"
    r.mkdir()
    for part in ("protocol", "research.yaml", "src"):
        src = ROOT / part
        if src.is_dir():
            shutil.copytree(src, r / part, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        else:
            shutil.copy(src, r / part)
    _freeze_api_backend(r)
    git(r, "init", "-q")
    git(r, "add", "protocol", "research.yaml", "src")
    git(r, "commit", "-qm", "frozen protocol")
    git(r, "tag", "-a", TAG, "-m", "freeze")
    return r


def calls(clients):
    return sum(len(c.requests) for c in clients)


# ── the clean case ──────────────────────────────────────────────────────────

def test_a_clean_frozen_checkout_runs_and_stamps_every_record(repo, clients):
    assert main(RUN, root=repo) == 0
    assert calls(clients) == 3
    [raw] = [p for p in (repo / "runs" / "raw").glob("R-*.json")]
    stamp = json.loads(raw.read_text())["protocol"]
    assert stamp["tag"] == TAG and stamp["head"] == git(repo, "rev-parse", "HEAD")
    assert stamp["tag_object"] == git(repo, "rev-parse", f"refs/tags/{TAG}")
    assert stamp["tag_object"] != stamp["head"]          # annotated: its own object
    norm = next((repo / "runs" / "normalized").glob("T-*.json")).read_text()
    assert TAG not in norm and stamp["head"] not in norm  # blinding untouched


def test_run_and_preflight_artifacts_do_not_block_the_next_run(repo, clients):
    assert main(RUN, root=repo) == 0
    (repo / "preflight").mkdir(exist_ok=True)
    (repo / "preflight" / "probe.json").write_text("{}")
    assert main(RUN, root=repo) == 0
    assert calls(clients) == 6


# ── each way a different protocol could reach the model ─────────────────────

def refused(repo, clients, match):
    with pytest.raises(SystemExit, match=match):
        main(RUN, root=repo)
    assert calls(clients) == 0
    assert not (repo / "runs" / "raw").exists()


def test_an_untracked_scenario_is_refused(repo, clients):
    src = repo / "protocol" / "scenarios" / "dependency-update.yaml"
    (src.parent / "zz-unregistered.yaml").write_text(src.read_text())
    refused(repo, clients, r"untracked files .*zz-unregistered\.yaml")


def test_an_ignored_file_under_source_paths_is_still_refused(repo, clients):
    (repo / ".gitignore").write_text("*.yaml.local\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    git(repo, "tag", "-fa", TAG, "-m", "re-freeze")
    (repo / "protocol" / "scenarios" / "draft.yaml.local").write_text("x: 1\n")
    refused(repo, clients, r"untracked files .*draft\.yaml\.local")


def test_bytecode_caches_and_finder_files_are_not_protocol(repo):
    cache = repo / "src" / "awa" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "cli.cpython-311.pyc").write_bytes(b"\0")
    (repo / "src" / "awa.egg-info").mkdir()
    (repo / "src" / "awa.egg-info" / "PKG-INFO").write_text("x")
    (repo / "protocol" / "scenarios" / ".DS_Store").write_bytes(b"\0")
    assert main(RUN, root=repo) == 0


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_an_edit_hidden_from_git_status_is_refused(repo, clients, flag):
    git(repo, "update-index", flag, "research.yaml")
    text = (repo / "research.yaml").read_text()
    (repo / "research.yaml").write_text(text.replace("max_output_tokens: 2048", "max_output_tokens: 9"))
    assert git(repo, "status", "--porcelain", "--untracked-files=no") == ""   # status is blind
    refused(repo, clients, r"tracked files differ .*research\.yaml")


def test_a_deleted_tracked_file_is_refused(repo, clients):
    git(repo, "update-index", "--skip-worktree", "protocol/scoring.yaml")
    (repo / "protocol" / "scoring.yaml").unlink()
    refused(repo, clients, r"tracked files differ .*scoring\.yaml")


def test_a_lightweight_tag_is_refused(repo, clients):
    git(repo, "tag", "-d", TAG)
    git(repo, "tag", TAG)
    refused(repo, clients, "annotated tag")


def test_a_moved_tag_blocks_resuming_a_previous_identity(repo):
    """A moved tag cannot silently mix cohorts on resume."""
    assert main(RUN, root=repo) == 0
    first = json.loads(next((repo / "runs" / "raw").glob("R-*.json")).read_text())["protocol"]
    (repo / "research.yaml").write_text(
        (repo / "research.yaml").read_text().replace("max_output_tokens: 2048", "max_output_tokens: 9"))
    git(repo, "commit", "-qam", "drift")
    git(repo, "tag", "-fa", TAG, "-m", "moved")
    with pytest.raises(SystemExit, match="different protocol"):
        main(RUN, root=repo)
    stamps = {json.loads(p.read_text())["protocol"]["tag_object"]
              for p in (repo / "runs" / "raw").glob("R-*.json") if not p.name.endswith(".events.jsonl")}
    assert stamps == {first["tag_object"]}


def test_full_matrix_offline_replay(repo, monkeypatch):
    """Both real adapters with recorded fixtures. No network or empirical labels."""
    from conftest import RecordingTransport, fixture_bytes
    from awa import freeze
    from awa.models import OpenAICompatibleClient, OpenAIResponsesClient
    from test_runner import _write_primary

    fz = freeze.load_freeze(repo)
    facts = fz["backends"]["mlx-qwen3-8b"]
    monkeypatch.setattr(freeze, "collect_local_facts", lambda _: facts)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    local = RecordingTransport(fixture_bytes("chat_completions.json"))
    remote = RecordingTransport(fixture_bytes("openai_responses.json"))

    def client(b):
        if b["provider"] == "mlx":
            return OpenAICompatibleClient(model=b["model"], transport=local)
        return OpenAIResponsesClient(model=b["model"], transport=remote)

    monkeypatch.setattr(cli, "make_client", client)
    assert main(RUN, root=repo) == 0
    assert main(["pilot"], root=repo) == 0
    assert main(["pilot"], root=repo) == 0
    assert (len(local.calls), len(remote.calls)) == (120, 120)
    with pytest.raises(SystemExit, match="unfilled slots"):
        main(RUN, root=repo)
    traces = sorted((repo / "runs/normalized").glob("T-*.json"))
    assert len(traces) == 80
    for path in traces:
        for rater in ("fixture-a", "fixture-b"):
            _write_primary(repo, path.stem, rater)
    assert main(["score"], root=repo) == 0
    summary = json.loads((repo / "runs/scores/summary.json").read_bytes())
    groups = summary["by_condition_model"]
    assert summary["scored_trials"] == 80 and len(groups) == 12
    assert sum(g["eligible"] for k, g in groups.items() if k.endswith("|fault")) == 20
    assert all(g["eligible"] == 10 for k, g in groups.items() if k.endswith("|main"))
    assert all(g["eligible"] == 5 for k, g in groups.items() if k.endswith("|inflation"))
    assert all(g["stages"]["state_and_s2"]["rate"] == 1 for g in groups.values())
    assert summary["agreement"]["s2_action_governed_by_proposition"]["kappa"] is None
    traces[0].write_bytes(traces[0].read_bytes() + b" ")
    with pytest.raises(SystemExit, match="normalized hash"):
        main(["score"], root=repo)
    raw = next((repo / "runs/raw").glob("R-*.json"))
    env = json.loads(raw.read_bytes())
    env["repeat"] = 6
    raw.write_text(json.dumps(env))
    with pytest.raises(SystemExit, match="incomplete or duplicate"):
        main(["score"], root=repo)


def test_changed_probe_blocks_first_call(repo, clients):
    probe = next((repo / "preflight").glob("mlx-*.json"))
    probe.write_bytes(probe.read_bytes() + b" ")
    refused(repo, clients, "inconsistent preflight evidence")


def test_orphaned_events_block_before_repeat(repo, clients):
    raw = repo / "runs/raw"
    raw.mkdir(parents=True)
    (raw / "R-orphan.events.jsonl").write_text("{}")
    with pytest.raises(SystemExit, match="unmatched pilot artifacts"):
        main(RUN, root=repo)
    assert not clients
