"""Deterministic Spectre / SPICE / LVS log sanitizer (0 tokens).

Strips boilerplate before any Exception-Plane LLM call so only a trimmed
stack / error excerpt consumes tokens.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Lines that never help diagnosis — drop aggressively
_BOILERPLATE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^\s*$"),
    re.compile(r"Cadence\s+\(R\)", re.I),
    re.compile(r"Copyright\s+\(C\)", re.I),
    re.compile(r"All\s+Rights\s+Reserved", re.I),
    re.compile(r"^\s*Version\s+", re.I),
    re.compile(r"^\s*Build:\s*", re.I),
    re.compile(r"loading\s+model", re.I),
    re.compile(r"reading\s+netlist", re.I),
    re.compile(r"^\s*time\s*=\s*[\d.]+\s*$", re.I),
    re.compile(r"CPU\s+time", re.I),
    re.compile(r"peak\s+memory", re.I),
    re.compile(r"^\s*Command\s+line:\s*", re.I),
    re.compile(r"environment\s+variable", re.I),
]

# Keep lines matching error/warning signal (includes VBL lab-cluster footguns)
_SIGNAL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bfatal\b", re.I),
    re.compile(r"\berror\b", re.I),
    re.compile(r"\bsevere\b", re.I),
    re.compile(r"singular\s+matrix", re.I),
    re.compile(r"timestep\s+too\s+small", re.I),
    re.compile(r"non[\s-]?converg", re.I),
    re.compile(r"floating\s+node", re.I),
    re.compile(r"cannot\s+find\s+model", re.I),
    re.compile(r"missing\s+model", re.I),
    re.compile(r"unresolved", re.I),
    re.compile(r"\bLVS\b"),
    re.compile(r"\bDRC\b"),
    re.compile(r"Analysis:\s*\w+", re.I),
    re.compile(r"Net_\w+", re.I),
    re.compile(r"gmin|rbleed|dcop|dcOp", re.I),
    # virtuoso-bridge-lite / Spectre 21.1 lab patterns
    re.compile(r"SPECTRE-\d+", re.I),
    re.compile(r"input file has been re-specified", re.I),
    re.compile(r"XSTRM-\d+", re.I),
    re.compile(r"Translation failed", re.I),
    re.compile(r"OPEN_FAILED", re.I),
    re.compile(r"Remote command timed out", re.I),
    re.compile(r"license", re.I),
    re.compile(r"modal|dialog", re.I),
]

_PATH_RE = re.compile(r"(?:/[\w.-]+){2,}")
_HOME_RE = re.compile(r"/Users/[^/\s]+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


@dataclass
class SanitizedLog:
    text: str
    original_lines: int
    kept_lines: int
    truncated: bool

    @property
    def reduction_ratio(self) -> float:
        if self.original_lines == 0:
            return 0.0
        return 1.0 - (self.kept_lines / self.original_lines)


def _is_boilerplate(line: str) -> bool:
    return any(p.search(line) for p in _BOILERPLATE_PATTERNS)


def _is_signal(line: str) -> bool:
    return any(p.search(line) for p in _SIGNAL_PATTERNS)


def _redact(line: str) -> str:
    line = _HOME_RE.sub("/Users/<redacted>", line)
    line = _PATH_RE.sub(lambda m: "<path>" if len(m.group(0)) > 20 else m.group(0), line)
    line = _EMAIL_RE.sub("<email>", line)
    return line


def sanitize_eda_log(
    raw_log: str,
    *,
    max_chars: int = 4000,
    max_lines: int = 80,
    context_neighbors: int = 1,
) -> SanitizedLog:
    """Strip boilerplate; keep error-signal lines (+ neighbors); redact paths.

    This step is purely deterministic and must run before any LLM API call.
    """
    lines = raw_log.splitlines()
    original = len(lines)

    keep_idx: set[int] = set()
    for i, line in enumerate(lines):
        if _is_boilerplate(line):
            continue
        if _is_signal(line):
            for j in range(max(0, i - context_neighbors), min(len(lines), i + context_neighbors + 1)):
                if not _is_boilerplate(lines[j]):
                    keep_idx.add(j)

    # If nothing matched, fall back to last N non-boilerplate lines
    if not keep_idx:
        non_bp = [i for i, ln in enumerate(lines) if not _is_boilerplate(ln)]
        keep_idx = set(non_bp[-max_lines:])

    ordered = sorted(keep_idx)
    kept = [_redact(lines[i]) for i in ordered]

    truncated = False
    if len(kept) > max_lines:
        kept = kept[-max_lines:]
        truncated = True

    text = "\n".join(kept)
    if len(text) > max_chars:
        text = text[-max_chars:]
        truncated = True

    return SanitizedLog(
        text=text,
        original_lines=original,
        kept_lines=len(text.splitlines()) if text else 0,
        truncated=truncated,
    )
