from pathlib import Path

from nox.runtime.workspace import (
    copy_workspace,
    create_checker_snapshot,
    remove_snapshot,
    workspace_manifest,
)


def test_manifest_hashes_files_and_ignores_private_dirs(tmp_path: Path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret", encoding="utf-8")

    manifest = workspace_manifest(tmp_path)

    paths = {item["path"] for item in manifest["files"]}
    assert paths == {"a.txt"}
    assert len(manifest["digest"]) == 64


def test_copy_workspace_and_snapshot_cleanup(tmp_path: Path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    destination = tmp_path / "copy"
    copy_workspace(tmp_path, destination)
    assert (destination / "a.txt").read_text(encoding="utf-8") == "a"

    snapshot, manifest = create_checker_snapshot(tmp_path)
    try:
        assert (snapshot / "a.txt").exists()
        assert manifest["digest"]
        (snapshot / "checker-only.txt").write_text("x", encoding="utf-8")
        assert not (tmp_path / "checker-only.txt").exists()
    finally:
        remove_snapshot(snapshot)
    assert not snapshot.exists()
