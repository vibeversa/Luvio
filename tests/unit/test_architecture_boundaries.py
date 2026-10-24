"""Unit tests enforcing architectural boundaries in youtube-dub."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


def get_imports_from_file(file_path: Path) -> list[str]:
    """Parse a Python file into an AST and extract all imported module/symbol paths."""
    content = file_path.read_text(encoding="utf-8")
    tree = ast.parse(content, filename=str(file_path))
    imports: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                imports.append(f"{mod}.{alias.name}" if mod else alias.name)

    return imports


def check_no_runner_import(file_path: Path) -> None:
    """Assert that a file does not import app.orchestration.runner directly."""
    assert file_path.exists(), f"Target file {file_path} does not exist"
    imported = get_imports_from_file(file_path)

    forbidden = [
        imp for imp in imported if imp == "app.orchestration.runner" or imp.startswith("app.orchestration.runner.")
    ]
    assert not forbidden, (
        f"{file_path} violates architectural boundary by importing runner directly: {forbidden}. "
        f"It must only reach orchestration through app.studio.application.StudioApplication."
    )


def check_no_forbidden_imports(file_path: Path, forbidden_prefixes: list[str]) -> None:
    """Assert that a file does not import any module matching forbidden prefixes."""
    assert file_path.exists(), f"Target file {file_path} does not exist"
    imported = get_imports_from_file(file_path)

    violations = [imp for imp in imported if any(imp == p or imp.startswith(f"{p}.") for p in forbidden_prefixes)]
    assert not violations, (
        f"{file_path} violates architectural boundary by importing: {violations}. "
        f"Forbidden modules: {forbidden_prefixes}. "
        f"It must only reach underlying capabilities through app.studio.application.StudioApplication."
    )


class TestArchitectureBoundaries:
    """Enforce architectural layers and encapsulation across CLI and Studio."""

    def test_cli_does_not_import_orchestration_runner_directly(self):
        """app/cli.py must never import app.orchestration.runner directly."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        cli_path = repo_root / "app" / "cli.py"
        check_no_runner_import(cli_path)

    def test_cli_does_not_import_subprocess_download_or_process_manager_directly(self):
        """app/cli.py must never import subprocess, app.media.download, or app.util.process_manager directly."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        cli_path = repo_root / "app" / "cli.py"
        check_no_forbidden_imports(
            cli_path,
            ["subprocess", "app.media.download", "app.util.process_manager"],
        )

    def test_server_does_not_import_orchestration_runner_directly(self):
        """app/studio/server.py must never import app.orchestration.runner directly."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        server_path = repo_root / "app" / "studio" / "server.py"
        check_no_runner_import(server_path)

    def test_server_does_not_import_subprocess_download_or_process_manager_directly(self):
        """app/studio/server.py must never import subprocess, app.media.download, or app.util.process_manager directly."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        server_path = repo_root / "app" / "studio" / "server.py"
        check_no_forbidden_imports(
            server_path,
            ["subprocess", "app.media.download", "app.util.process_manager"],
        )

    @pytest.mark.parametrize(
        "snippet,should_fail",
        [
            ("import app.orchestration.runner", True),
            ("from app.orchestration import runner", True),
            ("from app.orchestration.runner import run_studio_job", True),
            ("from app.studio.application import StudioApplication", False),
            ("import os\nfrom pathlib import Path", False),
        ],
    )
    def test_ast_checker_detects_prohibited_imports(self, snippet: str, should_fail: bool, tmp_path: Path):
        """Verify that the AST check correctly catches prohibited imports and allows valid ones."""
        dummy_file = tmp_path / "test_import.py"
        dummy_file.write_text(snippet, encoding="utf-8")
        if should_fail:
            with pytest.raises(AssertionError, match="violates architectural boundary"):
                check_no_runner_import(dummy_file)
        else:
            check_no_runner_import(dummy_file)

    def test_no_legacy_v1_modules_imported_in_app(self):
        """Confirm no module in app/ imports any deleted legacy v1 module."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        app_dir = repo_root / "app"
        legacy_prefixes = (
            "app.pipeline",
            "app.segment_pipeline",
            "app.mixing",
            "app.timing",
            "app.manifest",
        )
        for py_file in app_dir.rglob("*.py"):
            imported = get_imports_from_file(py_file)
            for imp in imported:
                for prefix in legacy_prefixes:
                    assert not (imp == prefix or imp.startswith(f"{prefix}.")), (
                        f"{py_file} imports retired legacy module: {imp}"
                    )
