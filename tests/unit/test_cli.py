import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.progress import ExitCode


class TestCLI:
    def test_help_exits_0(self, capsys):
        with patch.object(sys, "argv", ["dub.py", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                from app.cli import main

                main()
            assert exc_info.value.code == 0

    def test_missing_args_exits_2(self, capsys):
        with patch.object(sys, "argv", ["dub.py"]):
            with pytest.raises(SystemExit) as exc_info:
                from app.cli import main

                main()
            assert exc_info.value.code == ExitCode.CLI_USAGE_ERROR

    def test_missing_input_exits_20(self, capsys):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_file = tmp_path / "missing.mp4"
            output_file = tmp_path / "output.mp4"
            with patch.object(sys, "argv", ["dub.py", "--input", str(input_file), "--output", str(output_file)]):
                with pytest.raises(SystemExit) as exc_info:
                    from app.cli import main

                    main()
                assert exc_info.value.code == ExitCode.INPUT_ERROR
