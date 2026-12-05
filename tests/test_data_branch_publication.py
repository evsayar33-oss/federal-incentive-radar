"""Integration checks with a local bare remote and two independent writers."""
import json
import subprocess
from pathlib import Path

import pytest

from radar import store

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/data_branch.sh"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True,
                                   stderr=subprocess.PIPE).strip()


@pytest.fixture
def checkout(tmp_path):
    remote = tmp_path / "remote.git"
    main = tmp_path / "main"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "main", str(main))
    git(main, "config", "user.name", "test")
    git(main, "config", "user.email", "test@example.com")
    (main / "README.md").write_text("main\n")
    git(main, "add", ".")
    git(main, "commit", "-m", "main")
    git(main, "remote", "add", "origin", str(remote))
    git(main, "checkout", "--orphan", "data")
    git(main, "rm", "-f", "README.md")
    (main / "prices.json").write_text('{"value":1}\n')
    git(main, "add", ".")
    git(main, "commit", "-m", "data")
    git(main, "push", "origin", "data")
    git(main, "checkout", "main")
    return main, remote


def action(repo, command):
    return subprocess.run(["bash", str(SCRIPT), command], cwd=repo, capture_output=True, text=True)


def competing_write(root, remote, relative, text):
    writer = root / "writer"
    git(root, "clone", "--branch", "data", str(remote), str(writer))
    git(writer, "config", "user.name", "other writer")
    git(writer, "config", "user.email", "other@example.com")
    path = writer / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(writer, "add", ".")
    git(writer, "commit", "-m", "concurrent update")
    git(writer, "push", "origin", "data")
    return git(writer, "rev-parse", "HEAD")


def test_unreachable_data_branch_does_not_create_empty_store(checkout):
    main, remote = checkout
    git(main, "remote", "set-url", "origin", str(remote / "missing"))
    result = action(main, "setup")
    assert result.returncode != 0
    assert not (main / "store").exists()
    assert not (main / ".data_base_sha").exists()


def test_label_only_race_preserves_labels_and_publishes_prices(checkout, tmp_path):
    main, remote = checkout
    assert action(main, "setup").returncode == 0
    (main / "store/prices.json").write_text('{"value":2}\n')
    competing_write(tmp_path, remote, "labels/labels.jsonl", '{"manual":true}\n')
    result = action(main, "publish")
    assert result.returncode == 0, result.stderr
    assert git(remote, "show", "data:prices.json") == '{"value":2}'
    assert git(remote, "show", "data:labels/labels.jsonl") == '{"manual":true}'


def test_newer_price_data_is_never_replaced_on_conflict(checkout, tmp_path):
    main, remote = checkout
    assert action(main, "setup").returncode == 0
    (main / "store/prices.json").write_text('{"value":2}\n')
    remote_head = competing_write(tmp_path, remote, "prices.json", '{"value":3}\n')
    result = action(main, "publish")
    assert result.returncode != 0
    assert git(remote, "rev-parse", "data") == remote_head
    assert git(remote, "show", "data:prices.json") == '{"value":3}'


def test_failed_json_write_preserves_previous_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "store_dir", lambda: tmp_path)
    store.save_json("state", {"last_good": 1})
    malformed = []
    malformed.append(malformed)
    with pytest.raises(ValueError):
        store.save_json("state", malformed)
    assert json.loads((tmp_path / "state.json").read_text()) == {"last_good": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]
