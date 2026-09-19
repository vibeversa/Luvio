import json
import pathlib
import subprocess
import sys

REQUIRED_FILES = [
    ".gitignore",
    ".env.example",
    "pyproject.toml",
    "dub.py",
    "README.md",
    "spike-notes.md",

    "app/__init__.py",
    "app/cli.py",
    "app/config.py",
    "app/errors.py",
    "app/logging.py",
    "app/models.py",
    "app/ffmpeg.py",
    "app/audio.py",
    "app/gemini.py",
    "app/wav.py",
    "app/pipeline.py",
    "app/progress.py",
    "app/metrics.py",

    "scripts/spike_live_translate.py",
    "scripts/generate_test_media.py",
    "scripts/validate_reliability.py",

    "tests/spike/test_spike.py",
    "tests/unit/test_config.py",
    "tests/unit/test_errors.py",
    "tests/unit/test_models.py",
    "tests/unit/test_ffmpeg_probe.py",
    "tests/unit/test_ffmpeg_mux.py",
    "tests/unit/test_audio.py",
    "tests/unit/test_wav.py",
    "tests/unit/test_gemini.py",
    "tests/unit/test_pipeline.py",
    "tests/unit/test_cli.py",
    "tests/unit/test_metrics.py",
    "tests/integration/test_gemini_live.py",
    "tests/fixtures/README.md",

    "docs/implementation-reports/step-001.md",
    "docs/implementation-reports/step-002.md",
    "docs/implementation-reports/step-003.md",
    "docs/implementation-reports/step-004.md",
    "docs/implementation-reports/step-005.md",
    "docs/implementation-reports/step-006.md",
    "docs/implementation-reports/step-007.md",
    "docs/implementation-reports/step-008.md",
    "docs/implementation-reports/step-009.md",
    "docs/implementation-reports/step-010.md",
    "docs/implementation-reports/step-011.md",

    "docs/validation-reports/step-000-baseline.md",
    "docs/validation-reports/step-001-validation.md",
    "docs/validation-reports/step-002-validation.md",
    "docs/validation-reports/step-003-validation.md",
    "docs/validation-reports/step-004-validation.md",
    "docs/validation-reports/step-005-validation.md",
    "docs/validation-reports/step-006-validation.md",
    "docs/validation-reports/step-007-validation.md",
    "docs/validation-reports/step-008-validation.md",
    "docs/validation-reports/step-009-validation.md",
    "docs/validation-reports/step-010-validation.md",
    "docs/validation-reports/step-011-validation.md",
    "docs/validation-reports/execution-state.md",
    "docs/validation-reports/final-validation.md",
]

APP_CODE_FILES = [
    "app/cli.py",
    "app/config.py",
    "app/errors.py",
    "app/logging.py",
    "app/models.py",
    "app/ffmpeg.py",
    "app/audio.py",
    "app/gemini.py",
    "app/wav.py",
    "app/pipeline.py",
    "app/progress.py",
    "app/metrics.py",
]

TEST_FILES = [
    "tests/spike/test_spike.py",
    "tests/unit/test_config.py",
    "tests/unit/test_errors.py",
    "tests/unit/test_models.py",
    "tests/unit/test_ffmpeg_probe.py",
    "tests/unit/test_ffmpeg_mux.py",
    "tests/unit/test_audio.py",
    "tests/unit/test_wav.py",
    "tests/unit/test_gemini.py",
    "tests/unit/test_pipeline.py",
    "tests/unit/test_cli.py",
    "tests/unit/test_metrics.py",
    "tests/integration/test_gemini_live.py",
]

COMMANDS = [
    [sys.executable, "-m", "pytest", "-q"],
    [sys.executable, "-m", "compileall", "app", "dub.py", "scripts", "tests"],
    [sys.executable, "dub.py", "--help"],
]

def read_text(path):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""

def check_files():
    missing = []
    empty = []
    too_small = []

    for file_path in REQUIRED_FILES:
        p = pathlib.Path(file_path)
        if not p.exists():
            missing.append(file_path)
            continue

        size = p.stat().st_size
        if size == 0:
            empty.append(file_path)
            continue

        if file_path.startswith("docs/"):
            if size < 100:
                too_small.append(file_path)
        elif file_path in [".env.example", "dub.py", "app/__init__.py", ".gitignore"]:
            # These files are legitimately small
            pass
        elif size < 200:
            too_small.append(file_path)

    return missing, empty, too_small

def check_code_quality():
    suspicious = []

    for file_path in APP_CODE_FILES:
        text = read_text(file_path)
        if "def " not in text and "class " not in text:
            suspicious.append(f"{file_path}: no function or class found")
        if "raise NotImplementedError" in text:
            suspicious.append(f"{file_path}: contains NotImplementedError")

    for file_path in TEST_FILES:
        text = read_text(file_path)
        if "def test_" not in text:
            suspicious.append(f"{file_path}: no test functions found")
        if "def test_" in text and "assert" not in text:
            suspicious.append(f"{file_path}: tests have no assert statements")

    return suspicious

def check_execution_state():
    state_path = pathlib.Path("docs/validation-reports/execution-state.md")
    problems = []

    if not state_path.exists():
        return ["execution-state.md missing"]

    text = state_path.read_text(encoding="utf-8", errors="ignore")

    for step_number in range(1, 12):
        key = f"Step {step_number:03d}:"
        matching = [line for line in text.splitlines() if key in line]

        if not matching:
            problems.append(f"{key} not found")
            continue

        line = matching[0]
        status = line.split(":", 1)[1].strip().upper()

        if status not in {"COMPLETED", "BLOCKED_EXTERNAL"}:
            problems.append(f"{key} has invalid status: {status}")

    return problems

def run_commands():
    results = []

    for command in COMMANDS:
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=1800,
            )
            results.append({
                "command": " ".join(command),
                "exit_code": completed.returncode,
                "stdout_tail": completed.stdout[-3000:],
                "stderr_tail": completed.stderr[-3000:],
            })
        except Exception as error:
            results.append({
                "command": " ".join(command),
                "exit_code": -1,
                "stdout_tail": "",
                "stderr_tail": str(error),
            })

    return results

def main():
    missing, empty, too_small = check_files()
    suspicious = check_code_quality()
    state_problems = check_execution_state()
    command_results = run_commands()

    command_failures = [
        result for result in command_results
        if result["exit_code"] != 0
    ]

    local_ok = (
        not missing
        and not empty
        and not too_small
        and not suspicious
        and not state_problems
        and not command_failures
    )

    result = {
        "status": "LOCAL_VERIFIED" if local_ok else "NOT_DONE",
        "missing_files": missing,
        "empty_files": empty,
        "too_small_files": too_small,
        "suspicious_code": suspicious,
        "execution_state_problems": state_problems,
        "command_failures": command_failures,
        "commands": command_results,
    }

    out_dir = pathlib.Path("docs/validation-reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "independent-done-check.json"
    out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    print(json.dumps({
        "status": result["status"],
        "missing_files": len(missing),
        "empty_files": len(empty),
        "too_small_files": len(too_small),
        "suspicious_code": len(suspicious),
        "execution_state_problems": len(state_problems),
        "command_failures": len(command_failures),
        "report": str(out_path),
    }, indent=2))

    if local_ok:
        print("LOCAL_VERIFIED")
        return 0

    print("NOT_DONE")
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
