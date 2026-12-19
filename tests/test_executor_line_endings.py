from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from xi.executor import RestrictedLocalExecutor


def test_direct_write_preserves_lf_bytes(tmp_path: Path) -> None:
    result = RestrictedLocalExecutor(tmp_path).execute(
        "apply_patch", {"path": "f.py", "content": "a\nb\nc\n"}
    )
    assert result.success is not False, result.output
    assert (tmp_path / "f.py").read_bytes() == b"a\nb\nc\n"


def test_model_supplied_crlf_bytes_are_preserved(tmp_path: Path) -> None:
    result = RestrictedLocalExecutor(tmp_path).execute(
        "apply_patch", {"path": "win.txt", "content": "a\r\nb\r\n"}
    )
    assert result.success is not False, result.output
    assert (tmp_path / "win.txt").read_bytes() == b"a\r\nb\r\n"
