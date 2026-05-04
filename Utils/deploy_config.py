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
import shutil
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
MAKEFILE_PATH = PROJECT_ROOT / "Makefile"
VSCODE_DIR = PROJECT_ROOT / ".vscode"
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

    write_json(VSCODE_DIR / "c_cpp_properties.json", generate_c_cpp_properties(variables))
    write_json(VSCODE_DIR / "launch.json", generate_launch(variables, ioc))

    if TASKS_TEMPLATE.exists():
        shutil.copy2(TASKS_TEMPLATE, VSCODE_DIR / "tasks.json")
        print(f"  Copied    : .vscode/tasks.json")
    else:
        print(f"  Warning   : {TASKS_TEMPLATE} not found — skipping tasks.json")


if __name__ == "__main__":
    main()
