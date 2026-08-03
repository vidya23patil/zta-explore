"""Deterministic Spectre netlist checker (DUT/TB/run roles).

Adapted from virtuoso-bridge-lite skills/netlist/scripts/check_spectre_netlist.py
— report-only, never rewrites (0 tokens).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_MOS_KEEP = ("l", "w", "nf", "fingers", "m", "multi")

ELEMENT_RE = re.compile(r"^(\s*)(\S+)\s*\(([^)]*)\)\s+(\S+)(.*)$")
SUBCKT_RE = re.compile(r"^\s*subckt\s+(\S+)\b", re.IGNORECASE)
ENDS_RE = re.compile(r"^\s*ends\b(?:\s+(\S+))?", re.IGNORECASE)
PARAM_RE = re.compile(r"([A-Za-z_]\w*)\s*=\s*(\"[^\"]*\"|\S+)")

RUN_DIRECTIVE_RE = re.compile(
    r"^\s*(?:ac|dc|tran|noise|pnoise|pss|stb|sp|hb|envlp|montecarlo|"
    r"save|probe|assert|checklimit|options|simulatorOptions)\b",
    re.IGNORECASE,
)
MODEL_DIRECTIVE_RE = re.compile(r"^\s*(?:include|library|section|endlibrary)\b", re.IGNORECASE)
PARAM_DIRECTIVE_RE = re.compile(r"^\s*(?:parameters|paramset)\b", re.IGNORECASE)

RANDOM_NODE_PATTERNS = (
    re.compile(r"^net\d+$", re.IGNORECASE),
    re.compile(r"^_net\d*$", re.IGNORECASE),
    re.compile(r"^[1-9]\d*$"),
    re.compile(r"^N_.+", re.IGNORECASE),
    re.compile(r"^mesh_\d+$", re.IGNORECASE),
)

GENERIC_INSTANCE_RE = re.compile(r"^[MRCVIX]\d+(?:\\?<\d+\\?>)?$", re.IGNORECASE)


@dataclass(frozen=True)
class Issue:
    severity: str
    category: str
    path: str
    line: int
    subject: str
    message: str


def logical_lines(text: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    buf = ""
    start_line = 0
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not buf and not line.strip():
            lines.append((lineno, ""))
            continue
        if line.rstrip().endswith("\\") and not line.rstrip().endswith("\\\\"):
            if not buf:
                start_line = lineno
            buf += line.rstrip()[:-1].rstrip() + " "
            continue
        if buf:
            line = buf + line.lstrip()
            lineno = start_line
            buf = ""
            start_line = 0
        lines.append((lineno, line))
    if buf:
        lines.append((start_line, buf.rstrip()))
    return lines


def split_comment(line: str) -> str:
    if "//" not in line:
        return line
    return line.split("//", 1)[0].rstrip()


def is_mos_model(model: str, inst: str) -> bool:
    ml, il = model.lower(), inst.lower()
    return (
        il.startswith("m")
        or ml.endswith("_mac")
        or any(x in ml for x in ("nch", "pch", "nmos", "pmos", "nfet", "pfet"))
    )


def check_netlist(
    path: Path | str,
    *,
    mode: str = "any",
    mos_keep: set[str] | None = None,
) -> list[Issue]:
    path = Path(path)
    keep = {k.lower() for k in (mos_keep or set(DEFAULT_MOS_KEEP))}
    issues: list[Issue] = []
    if not path.exists():
        return [
            Issue("error", "input", str(path), 0, str(path), "Input file does not exist.")
        ]

    subckt_depth = 0
    saw_subckt = False
    saw_run = False
    saw_top = False
    text = path.read_text(encoding="utf-8", errors="replace")

    for lineno, raw_line in logical_lines(text):
        line = split_comment(raw_line).strip()
        if not line or line.startswith(("*", "//")):
            continue
        if SUBCKT_RE.match(line):
            saw_subckt = True
            subckt_depth += 1
            continue
        if ENDS_RE.match(line):
            if subckt_depth == 0:
                issues.append(
                    Issue("error", "structure", str(path), lineno, "ends", "`ends` without subckt")
                )
            else:
                subckt_depth -= 1
            continue
        if RUN_DIRECTIVE_RE.match(line):
            saw_run = True
            if mode == "dut":
                issues.append(
                    Issue(
                        "warn",
                        "dut-boundary",
                        str(path),
                        lineno,
                        line.split()[0],
                        "DUT should not own analyses/saves/options",
                    )
                )
            continue
        if mode == "dut" and MODEL_DIRECTIVE_RE.match(line):
            issues.append(
                Issue(
                    "warn",
                    "dut-boundary",
                    str(path),
                    lineno,
                    line.split()[0],
                    "Model includes usually belong in run decks",
                )
            )
            continue
        if mode == "dut" and PARAM_DIRECTIVE_RE.match(line) and subckt_depth == 0:
            issues.append(
                Issue(
                    "warn",
                    "dut-boundary",
                    str(path),
                    lineno,
                    line.split()[0],
                    "Top-level parameters usually belong in run/TB decks",
                )
            )

        match = ELEMENT_RE.match(line)
        if not match:
            continue
        _ind, inst, pins, model, tail = match.groups()
        if subckt_depth == 0:
            saw_top = True
            if mode == "dut":
                issues.append(
                    Issue(
                        "warn",
                        "dut-boundary",
                        str(path),
                        lineno,
                        inst,
                        "Top-level elements often indicate TB content in DUT file",
                    )
                )
        if GENERIC_INSTANCE_RE.match(inst):
            issues.append(
                Issue(
                    "info",
                    "generic-instance",
                    str(path),
                    lineno,
                    inst,
                    "Generic instance name; rename when function known",
                )
            )
        for pin in pins.split():
            clean = pin.replace("\\<", "<").replace("\\>", ">")
            if any(p.match(clean) for p in RANDOM_NODE_PATTERNS):
                issues.append(
                    Issue(
                        "info",
                        "random-node",
                        str(path),
                        lineno,
                        pin,
                        "Random-looking node; rename when semantic meaning known",
                    )
                )
        if is_mos_model(model, inst):
            extras = sorted(
                {k for k, _ in PARAM_RE.findall(tail) if k.lower() not in keep}
            )
            if extras:
                issues.append(
                    Issue(
                        "warn",
                        "mos-tail-params",
                        str(path),
                        lineno,
                        inst,
                        "MOS params outside geometry keep-list: " + ", ".join(extras),
                    )
                )

    if subckt_depth:
        issues.append(
            Issue("error", "structure", str(path), 0, "subckt", "Unclosed subckt")
        )
    if mode == "any" and saw_subckt and (saw_run or saw_top):
        issues.append(
            Issue(
                "info",
                "monolithic-deck",
                str(path),
                0,
                "file",
                "Mixes subckt with run/TB content; consider DUT/TB/run split",
            )
        )
    return issues


def issues_as_dicts(issues: list[Issue]) -> list[dict]:
    return [asdict(i) for i in issues]
