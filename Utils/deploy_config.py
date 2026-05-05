#!/usr/bin/env python3
"""
deploy_config.py — Generates .vscode configuration files from the project Makefile.

Generates:
  .vscode/c_cpp_properties.json  — defines, includePath, compilerArgs from Makefile
  .vscode/launch.json            — executable from Makefile; device from .ioc; svdFile auto-resolved
  .vscode/tasks.json             — copied from Utils/tasks.json

Usage (from project root):
  python Utils/deploy_config.py
"""

import re
import json
import os
import subprocess
import csv
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
MAKEFILE_PATH = PROJECT_ROOT / "Makefile"
VSCODE_DIR = PROJECT_ROOT / ".vscode"
CLANGD_PATH = PROJECT_ROOT / ".clangd"
TASKS_TEMPLATE = SCRIPT_DIR / "tasks.json"
SVD_DIR = SCRIPT_DIR / "SVD_F4"


def parse_makefile(path: Path) -> dict:
    """
    Parse a Makefile and return a dict mapping variable names to lists of tokens.

    Handles multi-line values joined by backslash continuation.
    Does not evaluate $(VAR) macro references — returns literal tokens as-is.
    Supports =, :=, ?= (overwrite) and += (extend).
    """
    text = path.read_text(encoding="utf-8")

    # Join continuation lines: trailing \<newline> → single space
    text = re.sub(r"\\\n", " ", text)

    variables: dict[str, list[str]] = {}
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_\-]*)[ \t]*(\+|:|\?)?=[ \t]*(.*)", line)
        if not m:
            continue
        var, op, val = m.group(1), m.group(2), m.group(3).strip()
        tokens = val.split() if val else []
        if op == "+" and var in variables:
            variables[var].extend(tokens)
        else:
            variables[var] = tokens

    return variables


def generate_c_cpp_properties(variables: dict) -> dict:
    """Build c_cpp_properties.json content from parsed Makefile variables."""

    # Defines: strip -D prefix
    defines = [
        t[2:] for t in variables.get("C_DEFS", []) if t.startswith("-D")
    ]

    # Include paths: strip -I prefix, anchor to ${workspaceFolder}
    include_paths = [
        "${workspaceFolder}/" + t[2:]
        for t in variables.get("C_INCLUDES", [])
        if t.startswith("-I")
    ]

    # Compiler args: CPU flag(s) + -mthumb + FPU flag(s) + FLOAT-ABI flag(s)
    # Macro references such as $(CPU) are filtered out.
    compiler_args: list[str] = []
    for var in ("CPU", "FPU", "FLOAT-ABI"):
        compiler_args.extend(
            t for t in variables.get(var, []) if not t.startswith("$(")
        )

    if "-mthumb" not in compiler_args:
        # Insert -mthumb after the first element (-mcpu=...) to mirror MCU ordering
        compiler_args.insert(min(1, len(compiler_args)), "-mthumb")

    return {
        "configurations": [
            {
                "name": "STM32",
                "includePath": include_paths,
                "defines": defines,
                "intelliSenseMode": "gcc-arm",
                "compilerPath": "${env:ARMGCC_DIR}/arm-none-eabi-gcc.exe",
                "compilerArgs": compiler_args,
                "cStandard": "c11",
                "cppStandard": "c++17",
            }
        ],
        "version": 4,
    }


def generate_clangd(variables: dict) -> str:
    """Build .clangd content from parsed Makefile variables."""
    include_flags = [t for t in variables.get("C_INCLUDES", []) if t.startswith("-I")]
    define_flags = [t for t in variables.get("C_DEFS", []) if t.startswith("-D")]
    cpu_flags: list[str] = []
    for var in ("CPU", "FPU", "FLOAT-ABI"):
        cpu_flags.extend(t for t in variables.get(var, []) if not t.startswith("$("))
    if "-mthumb" not in cpu_flags:
        cpu_flags.insert(min(1, len(cpu_flags)), "-mthumb")

    lines: list[str] = [
        "CompileFlags:",
        "  CompilationDatabase: .",
        "  Compiler: arm-none-eabi-gcc",
        "  Add:",
    ]
    for flag in [*include_flags, *define_flags, *cpu_flags]:
        lines.append(f"    - {flag}")
    lines.extend([
        "Diagnostics:",
        "  UnusedIncludes: None",
        "  Suppress:",
        "    - unused-includes",
    ])

    return "\n".join(lines) + "\n"


def parse_ioc(project_root: Path) -> dict:
    """
    Parse the first *.ioc file found in project_root.
    Returns a dict of key=value pairs from the file.
    """
    ioc_files = list(project_root.glob("*.ioc"))
    if not ioc_files:
        return {}
    ioc_text = ioc_files[0].read_text(encoding="utf-8")
    result = {}
    for line in ioc_text.splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, val = line.partition("=")
            result[key.strip()] = val.strip()
    print(f"  Parsed    : {ioc_files[0].relative_to(project_root)}")
    return result


def resolve_device(ioc: dict) -> str:
    """
    Derive the Cortex-Debug device string from the .ioc Mcu.CPN field.

    STM32 CPN format: STM32[family][pins][flash][package][temp]
    e.g. STM32F411CEU6  →  device = STM32F411CE  (strip last 2 chars: package + temp grade)
    """
    cpn = ioc.get("Mcu.CPN", "")
    if not cpn:
        print("  Warning   : Mcu.CPN not found in .ioc — device will be empty")
        return ""
    device = cpn[:-2]  # strip package letter + temperature grade digit
    return device


def resolve_svd(device: str) -> str:
    """
    Find the best-matching SVD file for the given device name.

    Progressively strips trailing characters until a matching <name>.svd is found
    in SVD_DIR.  Returns a workspace-relative POSIX path, or empty string if none found.

    Example: STM32F411CE → tries STM32F411CE, STM32F411C, STM32F411 → matches STM32F411.svd
    """
    if not device:
        return ""
    candidate = device
    while candidate:
        svd_path = SVD_DIR / f"{candidate}.svd"
        if svd_path.exists():
            rel = svd_path.relative_to(PROJECT_ROOT)
            return "./" + rel.as_posix()
        candidate = candidate[:-1]
    return ""


def generate_launch(variables: dict, ioc: dict) -> dict:
    """Build launch.json content from parsed Makefile variables and .ioc data."""

    def first(var: str, fallback: str = "") -> str:
        tokens = variables.get(var, [])
        return tokens[0] if tokens else fallback

    target    = first("TARGET",    "firmware")
    build_dir = first("BUILD_DIR", "build")

    device   = resolve_device(ioc)
    svd_file = resolve_svd(device)

    if not device:
        print("  Warning   : could not determine device — launch.json will have empty device")
    if svd_file:
        print(f"  SVD       : {svd_file}")
    else:
        print("  Warning   : no matching SVD file found — svdFile will be omitted")

    config: dict = {
        "name": "Cortex Debug",
        "cwd": "${workspaceFolder}",
        "executable": f"./{build_dir}/{target}.elf",
        "request": "launch",
        "type": "cortex-debug",
        "runToEntryPoint": "main",
        "servertype": "openocd",
        "device": device,
        "configFiles": [
            "interface/stlink.cfg",
            "target/stm32f4x.cfg",
        ],
    }
    if svd_file:
        config["svdFile"] = svd_file

    return {
        "version": "0.2.0",
        "configurations": [config],
    }


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
    print(f"  Generated : {path.relative_to(PROJECT_ROOT)}")


def write_text(path: Path, data: str) -> None:
    path.write_text(data, encoding="utf-8")
    print(f"  Generated : {path.relative_to(PROJECT_ROOT)}")


def write_tasks(mode: str | None) -> None:
    """
    Generate .vscode/tasks.json from Utils/tasks.json.

    When mode is provided ("cursor" or "vscode"), set DEPLOY_CONFIG_MODE for
    the "Update Configs" task. If missing/None, leave env unset for auto-detect.
    """
    if not TASKS_TEMPLATE.exists():
        print(f"  Warning   : {TASKS_TEMPLATE} not found — skipping tasks.json")
        return

    raw = TASKS_TEMPLATE.read_text(encoding="utf-8")
    data = json.loads(raw)
    tasks = data.get("tasks", [])
    for task in tasks:
        if task.get("label") != "Update Configs":
            continue
        options = task.setdefault("options", {})
        env = options.setdefault("env", {})
        if mode in {"cursor", "vscode"}:
            env["DEPLOY_CONFIG_MODE"] = mode
        else:
            env.pop("DEPLOY_CONFIG_MODE", None)
            if not env:
                options.pop("env", None)
        break

    write_json(VSCODE_DIR / "tasks.json", data)


def has_cursor_process_wmic() -> bool:
    """Check process list with WMIC and look for Cursor.exe."""
    try:
        output = subprocess.check_output(
            ["wmic", "process", "get", "name,parentprocessid"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False

    for line in output.splitlines():
        if line.strip().lower().startswith("cursor.exe"):
            return True
    return False


def detect_mode() -> tuple[bool, str]:
    """
    Detect whether script is launched from Cursor.

    Optional override:
      DEPLOY_CONFIG_MODE=cursor | vscode
    """
    mode_override = os.environ.get("DEPLOY_CONFIG_MODE", "").strip().lower()
    if mode_override == "cursor":
        return True, "DEPLOY_CONFIG_MODE=cursor"
    if mode_override == "vscode":
        return False, "DEPLOY_CONFIG_MODE=vscode"

    term_program = os.environ.get("TERM_PROGRAM", "").lower()
    if term_program == "cursor":
        return True, "TERM_PROGRAM=cursor"
    if os.environ.get("CURSOR_TRACE_ID"):
        return True, "CURSOR_TRACE_ID"
    if os.environ.get("CURSOR_AGENT"):
        return True, "CURSOR_AGENT"
    if os.environ.get("CURSOR_EXTENSION_HOST_ROLE"):
        return True, "CURSOR_EXTENSION_HOST_ROLE"

    vscode_pid = os.environ.get("VSCODE_PID", "").strip()
    if vscode_pid:
        try:
            output = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {vscode_pid}", "/FO", "CSV", "/NH"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            if output and "No tasks are running" not in output:
                row = next(csv.reader([output]), [])
                image_name = row[0] if row else ""
                if "cursor" in image_name.lower():
                    return True, f"VSCODE_PID process={image_name}"
                return False, f"VSCODE_PID process={image_name}"
        except Exception:
            # Ignore probe errors and continue with other heuristics.
            pass

    # Cursor is Electron/VSCode-based: infer by VSCode env values that contain "cursor".
    for key in ("VSCODE_CWD", "VSCODE_NLS_CONFIG", "VSCODE_PROCESS_TITLE"):
        value = os.environ.get(key, "")
        if "cursor" in value.lower():
            return True, f"{key} contains 'cursor'"

    if has_cursor_process_wmic():
        return True, "wmic process list contains Cursor.exe"

    return False, "default vscode fallback"


def run_compiledb() -> None:
    """Regenerate compile_commands.json via compiledb wrapper."""
    cmd = ["compiledb", "make", "-Bn"]
    try:
        subprocess.run(
            cmd,
            cwd=PROJECT_ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print("  Generated : compile_commands.json (compiledb make -Bn)")
    except FileNotFoundError:
        print("  Warning   : 'compiledb' not found — skipping compile_commands.json generation")
    except subprocess.CalledProcessError as exc:
        print(f"  Warning   : compiledb failed with exit code {exc.returncode}")


def ensure_utils_include(path: Path) -> None:
    """
    Ensure 'include Utils/utils.mk' is present in the Makefile.
    If missing, insert it before the '# *** EOF ***' line (or at the end of the file).
    """
    INCLUDE_LINE = "include Utils/utils.mk"
    SECTION_HEADER = "#######################################\n# utils\n#######################################"

    text = path.read_text(encoding="utf-8")

    if INCLUDE_LINE in text:
        return  # already present, nothing to do

    EOF_MARKER = "# *** EOF ***"
    insert_block = f"\n{SECTION_HEADER}\n{INCLUDE_LINE}\n\n"

    if EOF_MARKER in text:
        text = text.replace(EOF_MARKER, insert_block + EOF_MARKER)
    else:
        text = text.rstrip("\n") + "\n" + insert_block

    path.write_text(text, encoding="utf-8")
    print(f"  Updated   : Makefile — added 'include Utils/utils.mk'")


def main() -> None:
    print(f"Parsing   : {MAKEFILE_PATH.relative_to(PROJECT_ROOT)}")
    variables = parse_makefile(MAKEFILE_PATH)
    ioc = parse_ioc(PROJECT_ROOT)

    ensure_utils_include(MAKEFILE_PATH)

    VSCODE_DIR.mkdir(exist_ok=True)
    cursor_mode, mode_reason = detect_mode()
    mode_value = "cursor" if cursor_mode else "vscode"
    print(f"  Mode      : {'Cursor' if cursor_mode else 'VSCode'} ({mode_reason})")

    write_json(VSCODE_DIR / "launch.json", generate_launch(variables, ioc))
    write_tasks(mode_value)

    # Keep compile database/intellisense generation as the final step.
    if cursor_mode:
        write_text(CLANGD_PATH, generate_clangd(variables))
        print("  Skipped   : .vscode/c_cpp_properties.json (Cursor mode)")
        run_compiledb()
    else:
        write_json(VSCODE_DIR / "c_cpp_properties.json", generate_c_cpp_properties(variables))
        print("  Skipped   : compile_commands.json (VSCode mode)")


if __name__ == "__main__":
    main()
