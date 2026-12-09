#!/usr/bin/env python3
"""
NAME: lf_review_bot.py

PURPOSE:
    Review lanforge-scripts changes the way the team's reviewers do: fast static checks
    for the rules in lanforge_review_rules.md, plus an optional model review (Claude Code,
    the team's vLLM server, Xkiro, the Anthropic API, or a local Ollama model).

EXAMPLE:
    # 1. before the PR: every new commit on this branch vs master (says if a rebase is needed)
    ./review_bot/lf_review_bot.py --pr-to master --llm vllm

    # 2. after the PR (GitHub Actions): every commit in PR N, posted as one review
    ./review_bot/lf_review_bot.py --post-pr 14 --llm vllm          # prints it
    ./review_bot/lf_review_bot.py --post-pr 14 --llm vllm --yes    # posts it (needs GITHUB_TOKEN)

    # model: --llm nvidia (needs NVIDIA_API_KEY) | xkiro (needs XKIRO_API_KEY)
    #        | vllm (the team's server, no key) | claude-code
    #        | off (static checks only)
    #        --url http://HOST:8000/v1 --model NAME for another server or model
    # show everything, not only warn/block: --min-severity info

EXIT CODE:
    --pr-to: 0 when no finding is at block, 1 otherwise. Model findings are advice and never fail.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
VLLM_URL = "http://10.28.3.173:8000/v1"  # the team's vLLM server; override with --url or $LF_REVIEW_URL
DEFAULT_RULES = HERE / "lanforge_review_rules.md"
SEVERITY_ORDER = {"block": 0, "warn": 1, "info": 2}

LENSES = {
    "correctness": "general code review, with or without a rule: bugs, wrong logic, unhandled edge cases "
                   "(empty lists, None, missing keys, bad user input), wrong return values or types, resource "
                   "leaks (files, sockets, processes), race conditions, security problems (shell injection, "
                   "secrets in code), and needless slowness",
    "hygiene": "commit split and message, lint suppression, whitespace-only edits mixed with logic, dead or "
               "commented-out code (rules C01-C06, P03, P04, P11)",
    "readability": "comments that are too long, generic or redundant; missing or wordy docstrings; naming; "
                   "needlessly long conditionals and parentheses (rules P01, P05, P06, P09, P10, P13)",
    "architecture": "exits or prints in library code, edits to generated code, re-implementing helpers that "
                    "already exist, globals and nested functions (rules L01, L02, L03, P12, P14)",
    "usability": "--help text, units and allowed values, runnable examples, log messages an end user can act "
                 "on, exit codes (rules L07, L08, P02, P15)",
    "behaviour": "LANforge CLI/JSON semantics, waiting on sleep() instead of state, timeouts, error paths, "
                 "mutable defaults, broad try/except, untested behaviour changes (rules L04, L06, L09, P07, P08)",
}

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "rule_id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["block", "warn", "info"]},
                    "lens": {"type": "string"},
                    "message": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["file", "line", "end_line", "rule_id", "severity", "lens", "message", "suggestion"],
                "additionalProperties": False,
            },
        },
        "improvements": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "findings", "improvements"],
    "additionalProperties": False,
}


@dataclass
class Finding:
    file: str
    line: int
    rule_id: str
    severity: str
    message: str
    suggestion: str = ""
    source: str = "static"
    lens: str = ""
    end_line: int = 0  # last line of a block the finding is about; 0 for a one-line finding

    @property
    def anchor(self) -> int:
        """The line a comment hangs under: the last line of its range."""
        return max(self.line, self.end_line)


@dataclass
class Hunk:
    new_start: int
    lines: list = field(default_factory=list)  # (tag, new_lineno or None, text); tag in "+- "

    @property
    def added(self):
        return [(n, t) for tag, n, t in self.lines if tag == "+"]

    @property
    def removed(self):
        return [t for tag, _, t in self.lines if tag == "-"]

    def whitespace_only(self) -> bool:
        add = [t for _, t in self.added]
        rem = self.removed
        if not add and not rem:
            return False

        def squash(lines):
            return re.sub(r"\s+", "", "".join(lines))
        return squash(add) == squash(rem)


@dataclass
class FileDiff:
    path: str
    status: str = "M"  # A, M, D, R
    hunks: list = field(default_factory=list)
    content: list = field(default_factory=list)  # new file content, 1-based via content[n - 1]

    @property
    def added(self):
        return [a for h in self.hunks for a in h.added]


# ----------------------------------------------------------------------------- git

def git(*args, check=True) -> str:
    proc = subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def parse_diff(text: str) -> list:
    files, cur, hunk = [], None, None
    new_no = 0
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", raw)
            cur = FileDiff(path=m.group(2) if m else raw.split()[-1])
            files.append(cur)
            hunk = None
        elif cur is None:
            continue
        elif raw.startswith("new file mode"):
            cur.status = "A"
        elif raw.startswith("deleted file mode"):
            cur.status = "D"
        elif raw.startswith("rename to "):
            cur.status = "R"
        elif raw.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            new_no = int(m.group(1)) if m else 0
            hunk = Hunk(new_start=new_no)
            cur.hunks.append(hunk)
        elif hunk is not None and raw[:1] in "+- " and not raw.startswith(("+++", "---")):
            tag, body = raw[:1], raw[1:]
            if tag == "-":
                hunk.lines.append(("-", None, body))
            else:
                hunk.lines.append((tag, new_no, body))
                new_no += 1
    return files


def _wanted(path: str, paths) -> bool:
    return not paths or any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in paths)


def load_change(rev: str | None, context: int, base: str | None = None, paths=None) -> tuple:
    """Return (files, commit_message_or_None) for commit REV, or the range BASE..REV."""
    if base:
        diff = git("diff", f"-U{context}", "--no-color", "--find-renames", base, rev)
        message = None
    else:
        diff = git("show", "--format=", f"-U{context}", "--no-color", "--find-renames", rev)
        message = git("log", "-1", "--format=%B", rev)
    files = [f for f in parse_diff(diff) if _wanted(f.path, paths)]
    for f in files:
        if f.status == "D":
            continue
        f.content = git("show", f"{rev}:{f.path}", check=False).splitlines()
    return [f for f in files if f.status != "D"], message


# --------------------------------------------------------------------- static checks

COND_RE = re.compile(r"^\s*(?:if|elif|while)\s*(\(.*\))\s*:\s*(?:#.*)?$")
COMMENTED_CODE_RE = re.compile(
    r"^(print\(|logger\.\w+\(|logging\.\w+\(|self\.[\w.]+\s*(=|\()|[\w.\[\]'\"]+\s*=\s*[^=\s]|"
    r"(if|elif|while) .+:$|else:$|for .+ in .+:$|return\s*$|return\s+[\w.\[\]()'\"]+$|import \w|"
    r"from [\w.]+ import|def \w+\(|class \w+[(:]|time\.sleep\(|exit\(|try:$|except\b.*:$|[\w.]+\(.*\)$)")
COMMENT_SKIP_RE = re.compile(r"^#(!|\s*(noqa|type:|-\*-|pylint|fmt:|TODO|FIXME|NOTE|XXX))", re.I)
IP_IN_STRING_RE = re.compile(
    r"[=(,:]\s*[rbfu]?[\"'](?:https?://)?((?:\d{1,3}\.){3}\d{1,3})(?::\d+)?/?[\"']")
HOME_PATH_RE = re.compile(r"[=(,:]\s*[rbfu]?[\"'](/home/\w+[^\"']*)[\"']")
PRINT_RE = re.compile(r"^\s*print\s*\(")
NOQA_RE = re.compile(r"#\s*(flake8\s*:\s*)?noqa\b", re.I)
STRING_RE = re.compile(r"[rbfuRBFU]*(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')")
OLD_FORMAT_RE = re.compile(r"\"\"\s*(%\s*[(\w]|\.format\()")
BARE_EXCEPT_RE = re.compile(r"^\s*except\s*:")
BROAD_EXCEPT_RE = re.compile(r"^\s*except\s+\(?\s*(Exception|BaseException)\b")
GLOBAL_RE = re.compile(r"^\s*global\s+\w")
EXIT_RE = re.compile(r"(?<![\w.])(sys\.exit|exit|quit|os\._exit)\s*\(")
SLEEP_RE = re.compile(r"(?<![\w])(time\.)?sleep\s*\(")
MUTABLE_DEFAULT_RE = re.compile(r"\b\w+\s*(?::\s*[^=,()]+)?=\s*(\[\]|\{\}|list\(\)|dict\(\)|set\(\))\s*[,)]")
DUP_HELPER_RE = re.compile(r"^\s*def\s+(duration_to_seconds|parse_duration|time_to_seconds|convert_to_seconds"
                           r"|duration_to_sec)\s*\(")
DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\(")
LIB_PREFIXES = ("py-json/", "lanforge_client/")
GENERATED_FILES = ("lanforge_client/lanforge_api.py",)


def _code_part(text: str) -> str:
    """The line without a trailing # comment (good enough: ignores # inside strings)."""
    stripped = text.lstrip()
    if stripped.startswith("#"):
        return ""
    idx = text.find("#")
    return text if idx < 0 or text.count('"', 0, idx) % 2 or text.count("'", 0, idx) % 2 else text[:idx]


def _is_code(body: str) -> bool:
    """True if a comment's text is valid Python, i.e. commented-out code rather than prose."""
    if not COMMENTED_CODE_RE.match(body):
        return False
    if re.match(r"^(else|try|finally)\s*:$|^(except|elif)\b.*:$", body):
        return True
    src = "def _f():\n    " + body + ("\n        pass" if body.endswith(":") else "")
    try:
        compile(src, "<comment>", "exec")
    except (SyntaxError, ValueError):
        return False
    return True


def _outer_parens(expr: str) -> bool:
    depth = 0
    for i, ch in enumerate(expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i == len(expr) - 1
    return False


def _main_block_lines(content: list) -> set:
    """Line numbers inside a top-level `if __name__ == ...:` block or `def main(`."""
    lines, inside = set(), False
    for n, text in enumerate(content, 1):
        if text and not text[0].isspace() and not text.startswith(("#", ")", "]", "}")):
            inside = text.startswith(("if __name__", "def main(", "async def main("))
        if inside:
            lines.add(n)
    return lines


def _string_lines(content: list) -> set:
    """Line numbers inside triple-quoted strings (docstrings, help epilogs)."""
    lines, open_quote = set(), None
    for n, text in enumerate(content, 1):
        if open_quote:
            lines.add(n)
        pos = 0
        while True:
            hits = [(text.find(q, pos), q) for q in ('"""', "'''") if (open_quote in (None, q))]
            hits = [(i, q) for i, q in hits if i >= 0]
            if not hits:
                break
            i, q = min(hits)
            open_quote = None if open_quote else q
            lines.add(n)
            pos = i + 3
    return lines


def _has_docstring(content: list, def_line: int) -> bool:
    depth, n = 0, def_line
    while n <= len(content):
        code = _code_part(content[n - 1])
        depth += code.count("(") - code.count(")")
        if depth <= 0 and code.rstrip().endswith(":"):
            break
        n += 1
    for text in content[n:n + 3]:
        s = text.strip()
        if not s:
            continue
        return bool(re.match(r"^[rbuRBU]?(\"\"\"|'''|\"|')", s))
    return False


def _block_end(content: list, n: int) -> int:
    """Last line of the indented block that line N opens (for example the body of an `except:`)."""
    indent = len(content[n - 1]) - len(content[n - 1].lstrip())
    last = n
    for m in range(n + 1, len(content) + 1):
        text = content[m - 1]
        if not text.strip():
            continue
        if len(text) - len(text.lstrip()) <= indent:
            break
        last = m
    return last


def _signature_end(content: list, n: int) -> int:
    """Last line of the `def` signature that starts on line N."""
    depth = 0
    for m in range(n, len(content) + 1):
        code = _code_part(content[m - 1])
        depth += code.count("(") - code.count(")")
        if depth <= 0 and code.rstrip().endswith(":"):
            return m
    return n


def check_python(f: FileDiff, findings: list) -> None:
    add = f.added
    if not add:
        return
    in_lib = f.path.startswith(LIB_PREFIXES)
    main_lines = _main_block_lines(f.content)
    str_lines = _string_lines(f.content)

    def report(line, rule, sev, msg, fix="", end=0):
        findings.append(Finding(f.path, line, rule, sev, msg, fix, end_line=end if end > line else 0))
        return findings[-1]

    # LF-C04: whitespace-only hunks mixed with logic hunks
    ws = [h for h in f.hunks if h.whitespace_only()]
    logic = [h for h in f.hunks if (h.added or h.removed) and not h.whitespace_only()]
    if ws and logic:
        ws_added = ws[0].added
        report(ws_added[0][0] if ws_added else ws[0].new_start, "LF-C04", "warn",
               f"{len(ws)} whitespace-only hunk(s) mixed with {len(logic)} logic hunk(s) in this file",
               "commit the whitespace/formatting changes separately (git add -p)",
               end=ws_added[-1][0] if ws_added else 0)

    comment_run, run_start = 0, 0
    comment_block = None  # the LF-P10 finding while its comment block goes on
    pending_sig = False
    for n, text in add:
        stripped = text.strip()
        code = _code_part(text)
        in_string = n in str_lines

        # comment-based rules
        if stripped.startswith("#") and not in_string:
            body = stripped.lstrip("#").strip()
            comment_run, run_start = (comment_run + 1, run_start or n)
            if comment_run == 6:
                comment_block = report(run_start, "LF-P10", "warn", "large comment block (6+ lines) added",
                                       "keep comments to a line or two; explain why, not what", end=n)
            elif comment_block:
                comment_block.end_line = n
            if not COMMENT_SKIP_RE.match(stripped) and body and _is_code(body):
                last = findings[-1] if findings else None
                if last and last.file == f.path and last.rule_id == "LF-P03" and last.anchor == n - 1:
                    last.end_line = n  # one comment for a run of commented-out lines
                    last.message = "commented-out code"
                else:
                    report(n, "LF-P03", "warn", f"commented-out code: `{stripped[:60]}`",
                           "delete it, or use logger.debug() for debug output")
        else:
            comment_run, run_start, comment_block = 0, 0, None

        if NOQA_RE.search(text):
            report(n, "LF-P04", "warn", "flake8 suppressed with noqa", "fix the lint warning instead")
        if not code.strip() or in_string:
            continue

        m = COND_RE.match(code)
        if m and _outer_parens(m.group(1)):
            report(n, "LF-P01", "info", "parentheses around the condition are not needed",
                   f"`{code.strip().split('(', 1)[0].strip()} {m.group(1)[1:-1].strip()}:`")
        if PRINT_RE.match(code):
            report(n, "LF-P02", "warn", "print() in new code", "use logger.info()/warning()/error()/debug()")
        if OLD_FORMAT_RE.search(STRING_RE.sub('""', code)):
            report(n, "LF-P05", "info", "%-formatting or .format() in new code", "use an f-string")
        if BARE_EXCEPT_RE.match(code):
            report(n, "LF-P08", "warn", "bare `except:` catches everything, even Ctrl-C",
                   "catch the specific exception and keep the try block small", end=_block_end(f.content, n))
        elif BROAD_EXCEPT_RE.match(code):
            report(n, "LF-P08", "info", "catching a broad Exception", "catch the specific exception you expect",
                   end=_block_end(f.content, n))
        if GLOBAL_RE.match(code):
            report(n, "LF-P12", "warn", "`global` statement", "use a class member or a module-level constant")
        if DUP_HELPER_RE.match(code):
            report(n, "LF-L03", "warn", "duplicate of an existing helper",
                   "use LFCliBase.parse_time() for durations")
        if in_lib and EXIT_RE.search(code) and n not in main_lines:
            report(n, "LF-L01", "block", "library code calls exit()",
                   "log the error and return it; let the calling script decide whether to exit")
        if SLEEP_RE.search(code):
            report(n, "LF-L04", "info", "sleep() used to wait",
                   "poll the port/CX state with a timeout, or comment why a fixed wait is needed")
        ip = IP_IN_STRING_RE.search(code)
        if ip and not ip.group(1).startswith(("127.", "0.", "255.")):
            report(n, "LF-L05", "warn", f"hard-coded IP {ip.group(1)}", "take it from an argument (e.g. --mgr)")
        home = HOME_PATH_RE.search(code)
        if home:
            report(n, "LF-L05", "warn", f"hard-coded path {home.group(1)}",
                   "take it from an argument or build it from Path.home()")

        dm = DEF_RE.match(code)
        if dm or pending_sig:
            if MUTABLE_DEFAULT_RE.search(code):
                report(n, "LF-P07", "block", "mutable default argument (shared between calls)",
                       "default to None and create the list/dict inside the function",
                       end=_signature_end(f.content, n) if dm else 0)
            pending_sig = not code.rstrip().endswith(":")
        if dm and not dm.group(2).startswith("__") and not _has_docstring(f.content, n):
            report(n, "LF-P09", "info", f"new function `{dm.group(2)}()` has no docstring",
                   "add a short docstring below the def: what it does and what it returns",
                   end=_signature_end(f.content, n))

    # LF-L07: script shebang and --help_summary
    runnable = any(t.startswith("if __name__") for t in f.content)
    if f.status == "A" and f.path.startswith("py-scripts/") and "/tests/" not in f.path and runnable \
            and not f.content[0].startswith("#!/usr/bin/env python3"):
        report(1, "LF-L07", "warn", "new script does not start with #!/usr/bin/env python3")
    removed = " ".join(t for h in f.hunks for t in h.removed)
    if "help_summary" in removed and not any("help_summary" in t for _, t in add):
        report(f.hunks[0].new_start, "LF-L07", "warn", "--help_summary was removed", "keep --help_summary")


def static_review(files: list) -> list:
    """Code checks on the changed lines; commit_checks() covers the commit messages."""
    findings = []
    for f in files:
        if f.path in GENERATED_FILES:
            findings.append(Finding(f.path, f.hunks[0].new_start if f.hunks else 1, "LF-L02", "block",
                                    "this file is generated by the LANforge GUI; edits are lost on regeneration",
                                    "put the change in the hand-written wrapper instead"))
        if f.path.endswith(".py"):
            check_python(f, findings)
    return findings


def check_message(message: str, files: list) -> list:
    out = []
    lines = message.splitlines() or [""]
    subject = lines[0].strip()

    def report(rule, sev, msg, fix=""):
        out.append(Finding("COMMIT_MSG", 1, rule, sev, msg, fix))

    names = {p for f in files for p in [Path(f.path).name, Path(f.path).stem, Path(f.path).parent.name, f.path] if p}
    m = re.match(r"^([\w.\-/]+)\s*:", subject)
    if subject.startswith(("Revert ", "Merge ")):
        pass
    elif not m or not ("." in m.group(1) or "/" in m.group(1) or m.group(1) in names):
        main = [f.path for f in files if f.path.startswith("py-scripts/")] or [f.path for f in files]
        example = Path(main[0]).name if main else "lf_script.py"
        report("LF-C01", "warn", "subject should start with the script name",
               f"`{example}: {subject[:50] or 'what changed'}`")
    if len(subject) > 100:
        report("LF-C05", "warn", f"subject is {len(subject)} characters", "keep it under ~100; details go in the body")
    if len(lines) > 1 and lines[1].strip():
        report("LF-C05", "warn", "no blank line after the subject")
    code_changed = any(f.path.endswith((".py", ".pl", ".sh", ".pm")) for f in files) or not files
    if code_changed and not re.search(r"(?im)^\s*verified\s*clis?\b", message):
        report("LF-C02", "warn", "no Verified CLI in the commit message",
               "add `VERIFIED CLI: python3 <script> --mgr ... ` with the command you tested")
    if not re.search(r"(?im)^signed-off-by:", message):
        report("LF-C03", "warn", "no Signed-off-by line", "commit with `git commit -s`")
    return out


# ------------------------------------------------------------------------ LLM review

def compact_rules(md: str) -> str:
    """Rule headings only, for small local models with short context."""
    return "\n".join(line[4:] for line in md.splitlines() if line.startswith("### "))


def render_diff(files: list, max_chars: int) -> str:
    parts = []
    for f in files:
        block = [f"=== {f.path} ({'new file' if f.status == 'A' else 'modified'})"]
        for h in f.hunks:
            block.append("@@")
            for tag, n, text in h.lines:
                block.append(f"{'' if n is None else n:>5} {tag} {text}")
        parts.append("\n".join(block))
    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n\n[diff truncated at {max_chars} characters]"
    return text


def build_prompt(files, message, static, rules_md, lenses) -> tuple:
    focus = "\n".join(f"- {name}: {LENSES[name]}" for name in lenses)
    if rules_md:
        role = ("review it as an experienced code reviewer would, and also the way this team's reviewers do, "
                "using the rule book below. The rule book holds the team's conventions; it is not a limit. "
                "A bug or design problem that no rule covers matters as much as a broken rule. "
                "Weigh issues the way the team does: use `info` for what reviewers usually let pass as a nit.")
    else:
        role = "review it as an experienced Python code reviewer would."
    system = (
        "You review changes to lanforge-scripts, the Python/Perl test automation for Candela LANforge "
        f"WiFi/Ethernet traffic generators. You see a change before it is committed; {role}\n\n"
        f"Review from these angles (put the angle's name in `lens`):\n{focus}\n\n"
        "How to report:\n"
        "- Report only problems in added or changed lines ('+' lines). Existing code that the change does "
        "not touch is out of scope.\n"
        "- `line` is the new-file line number printed at the left of the diff. Use 1 for the commit message "
        "and file COMMIT_MSG.\n"
        "- `end_line`: when the issue is about a block (a loop, an if/try block, a function, several related "
        "lines), the block's last line, so the comment covers all of it; otherwise the same as `line`.\n"
        "- Use the rule ID when a rule applies, otherwise `GENERAL`. Look at what the code does, not only "
        "at style: trace the changed logic and check that it does what the commit message says.\n"
        "- Severity: `block` only for clear bugs or broken rules marked block; `warn` for what a reviewer "
        "would ask to change; `info` for nits.\n"
        "- One finding per issue, a concrete suggestion (short code if it helps). No praise, no restating "
        "the diff. Do not repeat issues the static checker already reported.\n"
        "- `improvements`: up to 5 broader suggestions for the changed code (refactors, a test to run, "
        "missing help text) that are not defects. Empty if none.\n"
        "- If the change is fine, return an empty findings list and say so in `summary`.\n\n"
        "Reply with JSON only, matching this schema:\n"
        f"{json.dumps(REVIEW_SCHEMA)}"
        + (f"\n\n<rule_book>\n{rules_md}\n</rule_book>" if rules_md else ""))
    already = "\n".join(f"- {s.file}:{s.line} {s.rule_id} {s.message}" for s in static) or "- none"
    user = (f"What the change is for, and its commit messages:\n{message.strip() if message else '(none)'}\n\n"
            f"Static checker already reported:\n{already}\n\n"
            f"Change (new line numbers on the left):\n{files}")
    return system, user


RETRY_WAITS = (10, 20)  # seconds before the 2nd and 3rd try when the model server is down or busy


def _http_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    """POST PAYLOAD as JSON and return the JSON reply.

    A 5xx reply or a refused connection is tried again after 10 s and 20 s: model servers such as Xkiro
    have short outages. A timeout is not retried, since one try can already take minutes."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", **headers})
    for wait in RETRY_WAITS + (None,):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = " ".join(exc.read().decode(errors="replace").split())[:300]
            error = RuntimeError(f"HTTP {exc.code} from {url}: {body}")
            if exc.code < 500:
                raise error
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise
            error = RuntimeError(f"could not reach {url}: {exc.reason}")
        if wait is None:
            raise error
        print(f"lf_review_bot: {error}; trying again in {wait}s", file=sys.stderr)
        time.sleep(wait)


def _failure_reason(exc: Exception, llm: str) -> str:
    """A short reason for the PR status comment: 'failed: HTTP 521, the xkiro server is down'."""
    text = str(exc)
    code = re.search(r"HTTP (\d{3})\b", text)
    if code:
        n = int(code.group(1))
        why = {401: "the API key was rejected", 403: "the API key is not allowed to use this model",
               404: "the model or URL was not found", 429: "the rate limit was reached"}.get(
            n, f"the {llm} server is down or overloaded" if n >= 500 else "")
        return f"failed: HTTP {n}" + (f", {why}" if why else "")
    if isinstance(exc, TimeoutError) or "timed out" in text:
        return "failed: no answer before the timeout (--timeout)"
    if "could not reach" in text:
        return f"failed: could not reach the {llm} server"
    return f"failed: {text[:120]}"


def _parse_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise RuntimeError(f"model did not return JSON: {text[:200]!r}")
    return json.loads(text[start:end + 1], strict=False)  # allow raw newlines inside strings


def call_claude_code(system, user, args) -> dict:
    """Claude through the Claude Code CLI already logged in on this machine (no API key needed)."""
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("`claude` (Claude Code) not found on PATH")
    cmd = [exe, "-p", "--output-format", "json", "--json-schema", json.dumps(REVIEW_SCHEMA),
           "--system-prompt", system, "--tools", "", "--no-session-persistence",
           "--strict-mcp-config", "--setting-sources", ""]
    if args.model:
        cmd += ["--model", args.model]
    if args.effort:
        cmd += ["--effort", args.effort]
    proc = subprocess.run(cmd, input=user, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=args.timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}")
    out = json.loads(proc.stdout)
    if out.get("is_error"):
        raise RuntimeError(f"claude error: {out.get('result')}")
    return out.get("structured_output") or _parse_json(out.get("result", ""))


def call_anthropic(system, user, args) -> dict:
    """Claude through the official Anthropic SDK (ant auth login, or ANTHROPIC_API_KEY)."""
    try:
        import anthropic
    except ImportError:
        raise RuntimeError("the anthropic package is not installed: pip install anthropic")
    client = anthropic.Anthropic()
    response = client.beta.messages.create(
        model=args.model or "claude-opus-5-5",
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": args.effort, "format": {"type": "json_schema", "schema": REVIEW_SCHEMA}},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        timeout=args.timeout,
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to review this change")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


# OpenAI-compatible services: --llm name -> (default URL, $URL override, API key variable, default model)
OPENAI_SERVICES = {
    "vllm": (VLLM_URL, "LF_REVIEW_URL", "VLLM_API_KEY", None),  # None: the model the server runs
    "xkiro": ("https://api.xkiro.com/v1", "XKIRO_BASE_URL", "XKIRO_API_KEY", "qwen/qwen3-coder-plus:free"),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_BASE_URL", "NVIDIA_API_KEY",
               "nvidia/nemotron-3.5-lightning-30b-a3b"),
    "openai-compat": ("https://api.xkiro.com/v1", "XKIRO_BASE_URL", "XKIRO_API_KEY", "qwen/qwen3-coder-plus:free"),
}


def call_openai_compat(system, user, args, attempt=1) -> dict:
    """Any OpenAI-compatible chat service: NVIDIA, Xkiro, or a vLLM server (see OPENAI_SERVICES)."""
    key = os.environ.get(args.api_key_env) or ("none" if args.llm == "vllm" else "")
    if not key:
        raise RuntimeError(f"set {args.api_key_env} to your API key")
    if args.llm == "vllm" and not args.model:  # use whatever model the server is serving
        req = urllib.request.Request(args.base_url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            args.model = json.load(resp)["data"][0]["id"]
    body = {
        "model": args.model or OPENAI_SERVICES[args.llm][3],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "temperature": 0.1 if attempt == 1 else 0.3,  # a different request on retry skips a cached bad answer
    }
    if body["model"].startswith("nvidia/nemotron"):  # Nemotron thinks first; cap it so the answer still fits
        body.update({"max_tokens": 16384, "reasoning_budget": 8192,
                     "chat_template_kwargs": {"enable_thinking": True}})
    out = _http_json(args.base_url.rstrip("/") + "/chat/completions", body,
                     {"Authorization": f"Bearer {key}"}, args.timeout)
    answer = out["choices"][0]["message"].get("content")
    if not answer:
        raise RuntimeError(f"the model returned no answer (finish_reason: {out['choices'][0].get('finish_reason')})")
    return _parse_json(answer)


def call_ollama(system, user, args) -> dict:
    """A local model served by Ollama; nothing leaves the machine."""
    body = {
        "model": args.model or "qwen2.5:3b-instruct",
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "format": REVIEW_SCHEMA,
        "stream": False,
        "options": {"temperature": 0.1, "num_ctx": 16384},
    }
    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
    if not host.startswith("http"):
        host = "http://" + host
    out = _http_json(host.rstrip("/") + "/api/chat", body, {}, args.timeout)
    return _parse_json(out["message"]["content"])


BACKENDS = {
    "claude-code": call_claude_code,
    "anthropic": call_anthropic,
    "vllm": call_openai_compat,
    "xkiro": call_openai_compat,
    "nvidia": call_openai_compat,
    "openai-compat": call_openai_compat,
    "ollama": call_ollama,
}


def backend_problem(args) -> str:
    """Why the chosen model backend cannot run, or "" if it looks ready. Checked once per run."""
    if args.llm in ("xkiro", "nvidia", "openai-compat") and not os.environ.get(args.api_key_env):
        return f"{args.api_key_env} is not set in this shell (export {args.api_key_env}=...)"
    if args.llm == "claude-code" and not shutil.which("claude"):
        return "`claude` (Claude Code) is not on PATH"
    if args.llm == "anthropic":
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return "the anthropic package is not installed (pip install anthropic)"
    return ""


def llm_review(files, message, static, args) -> tuple:
    small = args.llm == "ollama"
    rules_md = "" if args.rules_mode == "none" else Path(args.rules).read_text()
    if args.rules_mode == "compact" or (args.rules_mode == "auto" and small):
        rules_md = compact_rules(rules_md)
    max_chars = args.max_diff_chars or (12000 if small else 80000)
    lenses = list(LENSES) if "all" in args.lens else args.lens
    system, user = build_prompt(render_diff(files, max_chars), message, static, rules_md, lenses)
    t0 = time.monotonic()
    for attempt in (1, 2):  # free/small models sometimes return broken JSON; ask once more
        try:
            if BACKENDS[args.llm] is call_openai_compat:
                data = call_openai_compat(system, user, args, attempt)
            else:
                data = BACKENDS[args.llm](system, user, args)
            break
        except ValueError as exc:
            if attempt == 2:
                raise RuntimeError(f"model returned invalid JSON twice ({exc})")
            print(f"lf_review_bot: invalid JSON from {args.llm} ({exc}), retrying...", file=sys.stderr)
    elapsed = time.monotonic() - t0
    known = {f.path for f in files} | {"COMMIT_MSG"}
    added = {(f.path, n) for f in files for n, _ in f.added}
    findings = []
    for item in data.get("findings") or []:
        sev = str(item.get("severity", "info")).lower()
        path = str(item.get("file", ""))
        if path not in known:  # models sometimes drop the folder
            path = next((k for k in known if k.endswith("/" + path) or Path(k).name == path), path)
        try:
            line = int(item.get("line") or 1)
        except (TypeError, ValueError):
            line = 1
        if path in known and path != "COMMIT_MSG" and not any((path, line + d) in added for d in range(-2, 3)):
            continue  # about code the change did not touch
        try:
            end = int(item.get("end_line") or line)
        except (TypeError, ValueError):
            end = line
        findings.append(Finding(path, line, str(item.get("rule_id") or "GENERAL"),
                                sev if sev in SEVERITY_ORDER else "info", str(item.get("message", "")).strip(),
                                str(item.get("suggestion", "")).strip(), source=args.llm,
                                lens=str(item.get("lens", "")),
                                end_line=end if line < end <= line + 60 else 0))
    return findings, str(data.get("summary", "")).strip(), [str(i) for i in data.get("improvements") or []], elapsed


# ---------------------------------------------------------------------------- output

def _color(enabled):
    codes = {"block": "\033[1;31m", "warn": "\033[33m", "info": "\033[36m", "dim": "\033[2m", "bold": "\033[1m",
             "add": "\033[32m", "del": "\033[31m"}

    def paint(kind, text):
        return f"{codes[kind]}{text}\033[0m" if enabled else text
    return paint


def _ranges(by_line) -> list:
    """(first, last) line of every comment in {anchor line: [Finding]}."""
    return [(f.line, f.anchor) for items in by_line.values() for f in items]


def _windows(f: FileDiff, by_line, around: int = 3):
    """Yield runs of diff lines (tag, new line number, text) covering each comment's lines plus context."""
    ranges = _ranges(by_line)
    for h in f.hunks:
        index = {n: i for i, (_, n, _) in enumerate(h.lines) if n is not None}
        spans = sorted([max(0, index[first] - around), min(len(h.lines), index[last] + around + 1)]
                       for first, last in ranges if first in index and last in index)
        merged = []
        for lo, hi in spans:
            if merged and lo <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        for lo, hi in merged:
            yield h.lines[lo:hi]


def _marked(by_line) -> set:
    """New-file lines covered by a comment, drawn with a bar so a multi-line comment shows its range."""
    return {n for first, last in _ranges(by_line) for n in range(first, last + 1)}


def _where(f: Finding) -> str:
    return f"lines {f.line}-{f.end_line}" if f.end_line else f"line {f.line}"


def _inline_by_file(review: dict, files: list) -> list:
    """[(FileDiff, {anchor line: [Finding]})] for the review's inline comments, in diff order."""
    by_path = defaultdict(lambda: defaultdict(list))
    for f in review["_inline"]:
        by_path[f.file][f.anchor].append(f)
    return [(fd, by_path[fd.path]) for fd in files if fd.path in by_path]


def _source(f: Finding) -> str:
    return "" if f.source == "static" else f"{f.source}{'/' + f.lens if f.lens else ''}"


def _plain(md: str) -> str:
    """The review body's Markdown as terminal text."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", md)
    text = re.sub(r"</?sub>", "", text)
    text = re.sub(r"^#+ ", "", text, flags=re.M)
    return re.sub(r"^_(.*)_$", r"\1", text, flags=re.M)


def print_review(title: str, review: dict, files: list, out=sys.stdout) -> None:
    """Print the review the way GitHub shows it: the summary, then each comment under its diff lines."""
    paint = _color(out.isatty() and not os.environ.get("NO_COLOR"))
    print(paint("bold", f"\n===== {title}"), file=out)
    for line in _plain(review["body"]).splitlines():
        print(f"  {line}", file=out)
    inline = _inline_by_file(review, files)
    if inline:
        print(paint("bold", "\n  Comments on the changed lines"), file=out)
    for fd, by_line in inline:
        print(f"\n  {paint('bold', fd.path)}", file=out)
        marked = _marked(by_line)
        for k, chunk in enumerate(_windows(fd, by_line)):
            if k:
                print(paint("dim", "         ..."), file=out)
            for tag, n, text in chunk:
                bar = "┃" if n in marked else "|"
                row = f"{'' if n is None else n:>7} {tag} {bar} {text}"
                print(paint({"+": "add", "-": "del"}.get(tag, "dim"), row), file=out)
                for f in by_line.get(n, []) if n is not None else []:
                    src = f" ({_source(f)})" if _source(f) else ""
                    print(f"{'':>9} " + paint(f.severity, f"^ [{f.severity.upper()}] {f.rule_id}")
                          + paint("dim", f" {_where(f)}{src}"), file=out)
                    for line in textwrap.wrap(f.message, 96):
                        print(f"{'':>11} {line}", file=out)
                    for line in textwrap.wrap(f"fix: {f.suggestion}", 96) if f.suggestion else []:
                        print(f"{'':>11} {paint('dim', line)}", file=out)


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def markdown_review(title: str, review: dict, files: list) -> str:
    """The same review as a Markdown file: the summary, then ```diff snippets with each comment below its line."""
    parts = [f"# {title}", review["body"]]
    inline = _inline_by_file(review, files)
    if inline:
        parts.append("## Comments on the changed lines")
    for fd, by_line in inline:
        parts.append(f"### `{fd.path}`")
        marked = _marked(by_line)
        for chunk in _windows(fd, by_line):
            block = []
            for tag, n, text in chunk:
                block.append(f"{tag}{'' if n is None else n:>6} {'▌' if n in marked else '|'} {text}")
                notes = by_line.get(n, []) if n is not None else []
                if not notes:
                    continue
                parts.append("````diff\n" + "\n".join(block) + "\n````")
                block = []
                for f in notes:
                    head = f"**{f.severity}** · `{f.rule_id}`" + (f" · {_source(f)}" if _source(f) else "")
                    body = f"{head} · {_where(f)}\n\n{f.message}"
                    if f.suggestion:
                        body += f"\n\n**Suggestion:** {f.suggestion}"
                    parts.append(_quote(body))
            if block:
                parts.append("````diff\n" + "\n".join(block) + "\n````")
    return "\n\n".join(parts) + "\n"


# ------------------------------------------------------------------------------ main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lf_review_bot.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.set_defaults(paths=None)
    g = p.add_argument_group("what to review (pick one)").add_mutually_exclusive_group(required=True)
    g.add_argument("--pr-to", dest="pr", metavar="BRANCH",
                   help="the new commits on this branch that are not in BRANCH (e.g. master); says if a rebase "
                        "is needed first")
    g.add_argument("--post-pr", type=int, metavar="N",
                   help="GitHub pull request N; prints the review, and posts it with --yes (needs GITHUB_TOKEN)")
    p.add_argument("--repo", help="with --post-pr: OWNER/REPO or a git remote (default: $GITHUB_REPOSITORY, origin)")
    p.add_argument("--yes", action="store_true", help="with --post-pr: really post the review")
    m = p.add_argument_group("model")
    m.add_argument("--llm", choices=["off", *BACKENDS], default=os.environ.get("LF_REVIEW_LLM", "off"),
                   help="who does the model review: nvidia, xkiro, vllm, claude-code, anthropic, ollama, or off "
                        "(static checks only, the default; or $LF_REVIEW_LLM)")
    m.add_argument("--model", help="model name (default: the backend's default; vllm: the model the server runs)")
    m.add_argument("--url", dest="base_url",
                   help="server for nvidia/xkiro/vllm (default: $LF_REVIEW_URL, else the service's own URL)")
    p.add_argument("--min-severity", choices=["block", "warn", "info"],
                   help="lowest severity to show: block, warn (default) or info (everything)")
    p.add_argument("--status-every", type=int, default=30, metavar="SECONDS",
                   help="with --post-pr --yes: post a PR comment when the review starts, update it every SECONDS "
                        "while the model works, and mark it complete at the end (default: 30; 0 turns it off)")
    p.add_argument("--report", metavar="FILE",
                   help="where to write the review as Markdown with diff snippets (default: "
                        "review_bot/reports/<branch>.md or pr-N.md; 'none' to skip)")
    # advanced: still work, hidden from --help to keep it short
    p.add_argument("--allow-behind", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-fetch", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--max-comments", type=int, default=25, help=argparse.SUPPRESS)
    p.add_argument("--save-reviews", metavar="FILE", help=argparse.SUPPRESS)
    p.add_argument("--skip-clean", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--lens", nargs="+", default=["all"], choices=["all", *LENSES], help=argparse.SUPPRESS)
    p.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"], help=argparse.SUPPRESS)
    p.add_argument("--api-key-env", help=argparse.SUPPRESS)
    p.add_argument("--rules", default=str(DEFAULT_RULES), help=argparse.SUPPRESS)
    p.add_argument("--rules-mode", choices=["auto", "full", "compact", "none"], default="auto", help=argparse.SUPPRESS)
    p.add_argument("--max-diff-chars", type=int, help=argparse.SUPPRESS)
    p.add_argument("--timeout", type=int, default=300, help=argparse.SUPPRESS)
    p.add_argument("--skip", default=os.environ.get("LF_REVIEW_SKIP_RULES", ""), help=argparse.SUPPRESS)
    p.add_argument("--fail-on", choices=["block", "warn", "never"], default="block", help=argparse.SUPPRESS)
    p.add_argument("--llm-can-block", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    return p


def failing_findings(findings, args) -> list:
    limit = SEVERITY_ORDER.get(args.fail_on, -1)
    return [f for f in findings if SEVERITY_ORDER[f.severity] <= limit
            and (f.source == "static" or args.llm_can_block)]


def resolve_target(target: str, fetch: bool) -> str:
    """Turn `master`, `origin/master` or `upstream/main` into a ref, fetching it first."""
    remotes = git("remote").split()
    remote, branch = "origin", target
    if "/" in target and target.split("/", 1)[0] in remotes:
        remote, branch = target.split("/", 1)
    if fetch and remote in remotes:
        print(f"lf_review_bot: fetching {remote} {branch} ...", file=sys.stderr)
        proc = subprocess.run(["git", "fetch", "--quiet", remote, branch], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        if proc.returncode != 0:
            print(f"lf_review_bot: fetch failed, using the last fetched {remote}/{branch} "
                  f"({proc.stderr.strip()[:200]})", file=sys.stderr)
    for ref in (f"{remote}/{branch}", branch):
        if git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).strip():
            return ref
    raise RuntimeError(f"cannot find branch {target!r} (tried {remote}/{branch} and {branch})")


def branch_status(target: str, head: str = "HEAD") -> dict:
    """How HEAD relates to TARGET: commits ahead/behind, merge commits, predicted rebase conflicts."""
    base = git("merge-base", head, target).strip()
    status = {
        "base": base,
        "ahead": git("rev-list", "--reverse", "--no-merges", f"{target}..{head}").split(),
        "merges": git("rev-list", "--merges", f"{target}..{head}").split(),
        "behind": int(git("rev-list", "--count", f"{head}..{target}").strip() or 0),
        "conflicts": [],
        "overlap": [],
    }
    if status["behind"]:
        theirs = set(git("diff", "--name-only", base, target).split())
        ours = set(git("diff", "--name-only", base, head).split())
        status["overlap"] = sorted(theirs & ours)
        proc = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", target, head],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if proc.returncode == 1:  # 1 = conflicts; first line is the tree id, then the conflicted paths
            status["conflicts"] = sorted({line for line in proc.stdout.splitlines()[1:] if line.strip()})
    return status


FIXUP_RE = re.compile(r"^(fixup!|squash!|amend!|wip\b|temp\b|tmp\b|test\b$|minor\b|fix typo|typo\b|"
                      r"address(ed)? (review )?comments?|review comments?|update\b$|changes\b$)", re.I)


def branch_findings(status: dict, target: str) -> list:
    out = []
    if status["behind"]:
        conflicts = status["conflicts"]
        detail = (f"; the rebase will conflict in {', '.join(conflicts[:5])}" if conflicts
                  else "; no conflicts expected")
        out.append(Finding("BRANCH", 1, "LF-B01", "warn",
                           f"{target} has {status['behind']} commit(s) that this branch does not have{detail}",
                           f"git rebase {target}, re-test, and push again"))
    for sha in status["merges"]:
        out.append(Finding("BRANCH", 1, "LF-B02", "warn",
                           f"merge commit {sha[:9]} in the branch: {git('log', '-1', '--format=%s', sha).strip()}",
                           f"rebase on {target} instead of merging it in (git rebase {target})"))
    for sha in status["ahead"]:
        subject = git("log", "-1", "--format=%s", sha).strip()
        if FIXUP_RE.match(subject):
            out.append(Finding("BRANCH", 1, "LF-B03", "warn", f"commit {sha[:9]} looks like a fixup: {subject!r}",
                               f"fold it into the commit it fixes: git rebase -i {target}"))
    return out


def print_rebase_advice(status: dict, target: str, paint) -> None:
    behind = status["behind"]
    print(paint("block" if status["conflicts"] else "warn",
                f"\n{target} has {behind} commit(s) that this branch does not have; rebase before review/PR."))
    if status["conflicts"]:
        print(paint("block", f"  The rebase will conflict in {len(status['conflicts'])} file(s):"))
        for path in status["conflicts"]:
            print(f"    {path}")
    elif status["overlap"]:
        print(f"  No conflicts expected, but {target} also changed: {', '.join(status['overlap'][:10])}")
        print("  Re-test those scripts after the rebase.")
    else:
        print("  No conflicts expected; the new upstream commits touch other files.")
    print(f"  Run:  git rebase {target}      (then run this check again)")


# -------------------------------------------------------- the review both modes run

def commit_checks(commits: list) -> list:
    """Checks that belong to each commit: its message (LF-C01..C05) and one script per commit (LF-C04)."""
    out = []
    for sha in commits:
        files, message = load_change(sha, context=0)
        found = check_message(message, files)
        scripts = sorted({f.path for f in files if f.path.startswith("py-scripts/") and f.path.endswith(".py")})
        if len(scripts) > 1:
            found.append(Finding("COMMIT_MSG", 1, "LF-C04", "info",
                                 f"{len(scripts)} scripts in one commit: {', '.join(Path(s).name for s in scripts)}",
                                 "use one commit per script unless they must change together"))
        for f in found:
            f.message = f"commit {sha[:9]}: {f.message}"
        out += found
    return out


def run_review(head: str, status: dict, target: str, about: str, args, notify=None) -> dict:
    """Review merge-base..HEAD the same way before the PR (--pr-to) and after it (--post-pr).

    Static checks run on the combined diff, the one GitHub shows; commit-message checks run per commit;
    branch checks look at rebase state, merge and fixup commits; then one model review sees the whole
    change with every commit message. NOTIFY, if given, is the PR status comment to keep up to date.
    """
    base = status["base"]
    files = load_change(head, context=3, base=base, paths=args.paths)[0]
    skipped = {r.strip() for r in args.skip.split(",") if r.strip()}
    static = static_review(files) + commit_checks(status["ahead"]) + branch_findings(status, target)
    static = [f for f in static if f.rule_id not in skipped]
    if notify:
        notify.step("static", f"✅ Static checks: {len(static)} finding(s) in {len(files)} file(s)")
    found, summary, improvements = [], "", []
    if args.llm != "off" and files:
        log = "\n\n".join(git("log", "-1", "--format=%h %B", sha).strip() for sha in status["ahead"])
        ctx = load_change(head, context=10, base=base, paths=args.paths)[0]
        if notify:
            notify.step("model", f"⏳ Model review ({args.llm}): running")
        t0 = time.monotonic()
        answer = ask_reviewers(["model"], ctx, f"{about}\n\nCommits:\n{log}", static, args,
                               progress=notify.progress if notify else None)["model"]
        if isinstance(answer, str):  # why it failed or was not asked
            summary = f"The {args.llm} model review {answer}, so this review has the static checks only."
            if notify:
                notify.step("model", f"⚠️ Model review ({args.llm}): {answer}; this review has the static checks only")
        else:
            found, summary, improvements = answer
            if notify:
                notify.step("model", f"✅ Model review ({args.llm}): {len(found)} finding(s) in "
                                     f"{time.monotonic() - t0:.0f}s")
    elif notify:
        notify.step("model", "➖ Model review: off (static checks only)")
    keys = {(f.file, f.line, f.rule_id) for f in static}
    found = [f for f in found if (f.file, f.line, f.rule_id) not in keys and f.rule_id not in skipped]
    return {"files": files, "findings": static + found, "summary": summary, "improvements": improvements,
            "readiness": merge_readiness(static), "model": found}


def report_path(value: str | None, name: str):
    if value == "none":
        return None
    return Path(value) if value else HERE / "reports" / (re.sub(r"[^\w.-]+", "_", name) + ".md")


def show_review(title: str, result: dict, head: str, args, report_name: str) -> dict:
    """Print the review, write it as Markdown with diff snippets, and return it as a GitHub review."""
    files = result["files"]
    valid_lines = {(f.path, num): (f.path, k) for f in files for k, h in enumerate(f.hunks)
                   for _, num, _ in h.lines if num is not None}  # (path, line) -> the hunk it is in
    review = build_github_review(result["findings"], result["summary"], result["improvements"],
                                 valid_lines, head, args, readiness_text(result["readiness"], result["model"]))
    if args.json:
        print(json.dumps({"title": title, "head": head, "findings": [asdict(f) for f in result["findings"]],
                          "summary": result["summary"], "improvements": result["improvements"],
                          "merge_readiness": {k: result["readiness"][k] for k in ("score", "band")}}, indent=2))
    else:
        print_review(title, review, files)
    path = report_path(args.report, report_name)
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown_review(title, review, files))
        sys.stdout.flush()  # keep this note after the printed review, not inside it
        print(f"\nlf_review_bot: review with diff snippets written to {path}", file=sys.stderr)
    if args.save_reviews:
        Path(args.save_reviews).write_text(json.dumps(
            {"title": title, "head_sha": head,
             "review": {k: v for k, v in review.items() if not k.startswith("_")}}, indent=2))
        print(f"lf_review_bot: saved the GitHub review to {args.save_reviews}", file=sys.stderr)
    return review


def review_branch(args) -> int:
    """Before the PR: review this branch's new commits against TARGET, exactly as --post-pr reviews a PR."""
    paint = _color(sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
    target = resolve_target(args.pr, fetch=not args.no_fetch)
    status = branch_status(target)
    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    commits = status["ahead"]
    print(f"lf_review_bot: {branch} vs {target}: {len(commits)} commit(s) to review, "
          f"{status['behind']} behind, merge base {status['base'][:9]}", file=sys.stderr)
    if status["behind"] and not args.allow_behind:
        print_rebase_advice(status, target, paint)
        print("\nStopped before reviewing. Rebase first, or pass --allow-behind to review anyway.")
        return 1
    if not commits:
        print(f"lf_review_bot: nothing to review; HEAD has no commits that {target} lacks")
        return 0
    head = git("rev-parse", "HEAD").strip()
    result = run_review(head, status, target, f"Branch {branch}, to be merged into {target}.", args)
    show_review(f"lf-review-bot: {branch} -> {target}, {len(commits)} commit(s)", result, head, args, branch)
    out = sys.stderr if args.json else sys.stdout  # keep --json output pure JSON
    counts = Counter(f.severity for f in result["findings"])
    totals = ", ".join(f"{counts[s]} {s}" for s in SEVERITY_ORDER if counts[s]) or "no findings"
    ready = result["readiness"]
    print(paint("bold", f"\nlf_review_bot: {totals} · merge readiness {ready['score']}/100 ({ready['band']})"),
          file=out)
    failing = failing_findings(result["findings"], args)
    if failing:
        print(f"lf_review_bot: {len(failing)} finding(s) at '{args.fail_on}' or worse; fix before opening the PR.",
              file=out)
        return 1
    return 0


# ----------------------------------------------------------------- merge readiness

# Points off per rule: the first finding of a rule costs FIRST, each repeat STEP more, never more than CAP.
# Counting per rule, not per line, keeps a big PR with five print() calls from scoring below a small PR
# with one real problem.
READINESS_COST = {"block": (30, 5, 40), "warn": (6, 2, 12), "info": (1, 1, 3)}
READINESS_BANDS = ((90, "Ready to merge"), (70, "Small fixes needed"), (50, "Needs work"), (0, "Major rework"))


def merge_readiness(static: list) -> dict:
    """Score 0-100 for how ready the change is to merge, from the static findings only.

    The model is left out because its findings change from run to run; the static checks see only the
    diff, the commit messages and the branch, so the same change always gets the same score. Any block
    finding caps the score at 49.
    -> {"score": 62, "band": "Needs work", "costs": [(30, "LF-L01", "block", 1), ...]}"""
    by_rule = {}
    for f in static:
        by_rule.setdefault((f.rule_id, f.severity), []).append(f)
    costs = []
    for (rule, sev), found in by_rule.items():
        first, step, cap = READINESS_COST[sev]
        costs.append((min(cap, first + step * (len(found) - 1)), rule, sev, len(found)))
    costs.sort(key=lambda c: (-c[0], SEVERITY_ORDER[c[2]], c[1]))
    score = max(0, 100 - sum(c[0] for c in costs))
    blocked = any(c[2] == "block" for c in costs)
    if blocked:
        score = min(score, 49)
        band = "Blocked until the block findings are fixed"
    else:
        band = next(name for floor, name in READINESS_BANDS if score >= floor)
    return {"score": score, "band": band, "costs": costs}


def readiness_text(readiness: dict, model: list) -> str:
    """The Merge readiness section of the review body."""
    lines = [f"**Merge readiness: {readiness['score']}/100 · {readiness['band']}**"]
    if readiness["costs"]:
        lines.append("Points off, biggest first:")
        for cost, rule, sev, count in readiness["costs"][:5]:
            lines.append(f"- −{cost} `{rule}` ({sev}, {count} place{'s' if count > 1 else ''})")
        rest = readiness["costs"][5:]
        if rest:
            lines.append(f"- −{sum(c[0] for c in rest)} for {len(rest)} smaller rule(s)")
    counts = Counter(f.severity for f in model)
    if counts:
        flagged = ", ".join(f"{counts[s]} {s}" for s in SEVERITY_ORDER if counts[s])
        lines.append(f"The model review also flagged {flagged}; check those by hand. They do not change the score.")
    lines.append("<sub>Scored from the static checks only, so the same change always gets the same score.</sub>")
    return "\n".join(lines)


# ----------------------------------------------------------------------- GitHub PRs

GITHUB_API = "https://api.github.com"


def github(method: str, path: str, token: str | None, payload=None):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "lf-review-bot"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(GITHUB_API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode()
            return json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub {method} {path}: HTTP {exc.code}: {exc.read().decode(errors='replace')[:300]}")


def resolve_repo(value: str | None) -> str:
    """OWNER/REPO from OWNER/REPO, a GitHub URL, or a git remote name (default: origin)."""
    value = value or os.environ.get("GITHUB_REPOSITORY") or "origin"
    if value in git("remote").split():
        value = git("remote", "get-url", value).strip()
    m = re.search(r"(?:github\.com[:/])?([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", value)
    if not m:
        raise RuntimeError(f"cannot work out the GitHub repo from {value!r}; use --repo OWNER/REPO")
    return f"{m.group(1)}/{m.group(2)}"


def _no_mentions(text: str) -> str:
    """Turn @name into `name` so posting never notifies anyone."""
    return re.sub(r"(?<![\w`])@([A-Za-z0-9][A-Za-z0-9-]*)", r"`\1`", text)


def build_github_review(findings, summary, improvements, valid_lines, head_sha, args, readiness="") -> dict:
    """One comment-only review: a body with the summary and findings off the diff, plus inline comments."""
    label = "lf-review-bot"
    note = (f"_Automated review: static checks from the lanforge-scripts rule book"
            f"{f' plus a model review ({args.llm})' if args.llm != 'off' else ''}. Advice only; "
            "people make the decision._")
    floor = SEVERITY_ORDER[args.min_severity]
    shown = [f for f in findings if SEVERITY_ORDER[f.severity] <= floor]
    hidden = len(findings) - len(shown)
    inline = [f for f in shown if (f.file, f.line) in valid_lines][:args.max_comments]
    for f in inline:  # GitHub needs a multi-line comment inside one hunk: cut the range at the hunk's end
        hunk = valid_lines[(f.file, f.line)]
        last = next((n for n in range(f.anchor, f.line, -1) if valid_lines.get((f.file, n)) == hunk), f.line)
        f.end_line = last if last > f.line else 0
    other = [f for f in shown if f not in inline]

    parts = [f"### 🤖 {label}", note] + ([readiness] if readiness else [])
    if not shown:
        parts.append("No comments on this change.")
    if summary:
        parts.append(summary)
    if other:
        items = []
        for f in other:
            where = f.file if f.file in ("COMMIT_MSG", "BRANCH") else f"{f.file}:{f.line}"
            fix = f" Fix: {f.suggestion}" if f.suggestion else ""
            items.append(f"- `{where}` **{f.rule_id}** ({f.severity}) {f.message}{fix}")
        parts.append("**Findings outside the changed lines**\n" + "\n".join(items))
    if improvements:
        parts.append("**Suggested improvements**\n" + "\n".join(f"- {i}" for i in improvements[:5]))
    if hidden:
        parts.append(f"<sub>{hidden} lower-severity finding(s) not shown (--min-severity info shows them).</sub>")
    comments = [{"path": f.file, "line": f.anchor, "side": "RIGHT",
                 **({"start_line": f.line, "start_side": "RIGHT"} if f.end_line else {}),
                 "body": _no_mentions(f"**{label}** · `{f.rule_id}` · {f.severity}\n\n{f.message}"
                                      + (f"\n\n**Suggestion:** {f.suggestion}" if f.suggestion else ""))}
                for f in inline]
    return {"commit_id": head_sha, "event": "COMMENT", "body": _no_mentions("\n\n".join(parts)),
            "comments": comments, "_clean": not shown, "_inline": inline}


STATUS_MARKER = "<!-- lf-review-bot:status -->"


def _run_url() -> str:
    """Link to this GitHub Actions run, or '' outside Actions."""
    parts = [os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")]
    return f"{parts[0]}/{parts[1]}/actions/runs/{parts[2]}" if all(parts) else ""


class StatusComment:
    """One PR comment telling reviewers the review started, is still running, and finished.

    Posted once and then edited in place, so it never floods the PR: every step updates it, and while
    the model works it is refreshed every --status-every seconds. Only with --post-pr --yes and a token.
    A status comment that cannot be posted or edited is logged and never stops the review.
    """

    def __init__(self, repo: str, n: int, token: str | None, head_sha: str, commits: int, args):
        self.repo, self.n, self.token = repo, n, token
        self.enabled = bool(token) and args.yes and args.status_every > 0
        self.every = args.status_every
        self.head, self.commits, self.llm = head_sha[:7], commits, args.llm
        self.t0 = time.monotonic()
        self.started_at = time.strftime("%H:%M UTC", time.gmtime())
        self.steps = {}  # step name -> line, in the order they started
        self.comment_id = None
        self.edited = 0.0
        self.lock = threading.Lock()

    def _send(self, headline: str) -> None:
        run = _run_url()
        lines = "\n".join(f"- {line}" for line in self.steps.values())
        body = (f"{STATUS_MARKER}\n### 🤖 lf-review-bot · {headline}\n\n"
                f"Commit `{self.head}` · {self.commits} commit(s) · model review: {self.llm}\n\n{lines}\n\n"
                f"<sub>Started {self.started_at}, {time.monotonic() - self.t0:.0f}s ago"
                + (f" · [workflow run]({run})" if run else "") + "</sub>")
        try:
            if self.comment_id is None:
                self.comment_id = github("POST", f"/repos/{self.repo}/issues/{self.n}/comments", self.token,
                                         {"body": body})["id"]
            else:
                github("PATCH", f"/repos/{self.repo}/issues/comments/{self.comment_id}", self.token, {"body": body})
            self.edited = time.monotonic()
        except (RuntimeError, KeyError, TypeError) as exc:
            print(f"lf_review_bot: status comment not updated ({exc}); the review goes on", file=sys.stderr)
            self.enabled = False

    def step(self, name: str, line: str, headline: str = "⏳ reviewing", send: bool = True) -> None:
        """Set the line for step NAME and update the comment (send=False: only remember it for the next update)."""
        if not self.enabled:
            return
        with self.lock:
            self.steps[name] = line
            if send:
                self._send(headline)

    def start(self) -> None:
        self.step("static", "⏳ Static checks: running", "⏳ review started")

    def progress(self, seconds: float) -> None:
        """Called while the model works; refreshes the comment at most every --status-every seconds."""
        if self.enabled and time.monotonic() - self.edited >= self.every:
            self.step("model", f"⏳ Model review ({self.llm}): still running, {seconds:.0f}s so far",
                      "⏳ still reviewing")

    def finish(self, line: str) -> None:
        self.step("done", line, f"✅ review complete in {time.monotonic() - self.t0:.0f}s")

    def fail(self, line: str) -> None:
        self.step("done", line, "❌ review stopped")


def post_review(repo: str, n: int, token: str, review: dict) -> dict:
    """POST one review. If GitHub rejects an inline position (HTTP 422), move the comments into the body."""
    review = {k: v for k, v in review.items() if not k.startswith("_")}
    try:
        return github("POST", f"/repos/{repo}/pulls/{n}/reviews", token, review)
    except RuntimeError as exc:
        if "HTTP 422" not in str(exc) or not review["comments"]:
            raise
    extra = "\n".join(f"- `{c['path']}:{c.get('start_line', c['line'])}` " + c["body"].replace("\n\n", " ")
                      for c in review["comments"])
    review = {**review, "comments": [], "body": review["body"] + "\n\n**Line comments**\n" + extra}
    return github("POST", f"/repos/{repo}/pulls/{n}/reviews", token, review)


def ask_reviewers(targets, ctx, pr_text, static, args, progress=None) -> dict:
    """Ask the model for each reviewer, all at once, printing progress as it goes.

    Returns {target: (findings, summary, improvements)} on success, or {target: "failed: <why>"/"was not run"}.
    PROGRESS, if given, is called every few seconds with how long the model has been working.
    """
    running, lock, stop = {}, threading.Lock(), threading.Event()
    refused = []  # a 401/403/429 means the remaining reviewers would fail the same way

    def label(target):
        return "model review" if target == "model" else f"{target}-review"

    def one(target):
        if refused:
            print(f"lf_review_bot: {label(target)} not asked ({args.llm} refused an earlier request "
                  f"with {refused[0]})", file=sys.stderr)
            return target, "was not run"
        with lock:
            running[target] = time.monotonic()
        print(f"lf_review_bot: asking {args.llm} for the {label(target)}...", file=sys.stderr)
        try:
            found, summary, improvements, secs = llm_review(ctx, pr_text, static, args)
            print(f"lf_review_bot: {label(target)} done in {secs:.0f}s", file=sys.stderr)
            return target, (found, summary, improvements)
        except Exception as exc:
            print(f"lf_review_bot: {label(target)} failed: {exc}", file=sys.stderr)
            match = re.search(r"HTTP (401|403|429)\b", str(exc))
            if match:
                refused.append(match.group(0))
            return target, _failure_reason(exc, args.llm)
        finally:
            with lock:
                running.pop(target, None)

    def heartbeat():
        printed = time.monotonic()
        while not stop.wait(5):
            with lock:
                now = time.monotonic()
                busy = ", ".join(f"{label(t)} {now - t0:.0f}s" for t, t0 in running.items())
                longest = max((now - t0 for t0 in running.values()), default=0)
            if busy and now - printed >= 20:
                print(f"lf_review_bot: still working: {busy}", file=sys.stderr)
                printed = now
            if busy and progress:
                progress(longest)

    if len(targets) > 1:
        print(f"lf_review_bot: {len(targets)} reviewers at once", file=sys.stderr)
    beat = threading.Thread(target=heartbeat, daemon=True)
    beat.start()
    # Daemon threads and short joins: a cancel (SIGINT/SIGTERM) or Ctrl-C stops the run at once,
    # instead of waiting for a slow model call to time out.
    results = {}
    workers = [threading.Thread(target=lambda t=target: results.update([one(t)]), daemon=True) for target in targets]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            while worker.is_alive():
                worker.join(0.5)
    finally:
        stop.set()
    return {target: results.get(target, "was not run") for target in targets}


def review_pull_request(args) -> int:
    """After the PR: review GitHub PR N exactly as --pr-to reviews a branch, and post it as one review."""
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo, n = resolve_repo(args.repo), args.post_pr
    try:
        pr = github("GET", f"/repos/{repo}/pulls/{n}", token)
    except RuntimeError as exc:
        if "HTTP 401" not in str(exc) or not token:
            raise
        print("lf_review_bot: GITHUB_TOKEN was rejected (401); reading the public PR without it. "
              "Posting needs a valid token.", file=sys.stderr)
        pr = github("GET", f"/repos/{repo}/pulls/{n}", None)
        if args.yes:
            raise RuntimeError("GITHUB_TOKEN is invalid, so nothing can be posted; see the README for a new token")
    head_sha, base_ref = pr["head"]["sha"], pr["base"]["ref"]
    print(f"lf_review_bot: {repo}#{n} \"{pr['title']}\" ({pr['head']['ref']} -> {base_ref}, {pr['state']})",
          file=sys.stderr)
    git("fetch", "--quiet", f"https://github.com/{repo}.git",
        f"+refs/pull/{n}/head:refs/lf-review/pr-{n}", f"+refs/heads/{base_ref}:refs/lf-review/pr-{n}-base")
    status = branch_status(f"refs/lf-review/pr-{n}-base", head_sha)
    notify = StatusComment(repo, n, token, head_sha, len(status["ahead"]), args)
    notify.start()
    # Actions stops a run with SIGTERM when a newer push cancels it; turn that into an exit we can report
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        about = f"Pull request #{n}: {pr['title']}\n\n{(pr.get('body') or '').strip()}"
        result = run_review(head_sha, status, f"origin/{base_ref}", about, args, notify=notify)
        title = f"lf-review-bot: {repo}#{n} {pr['head']['ref']} -> {base_ref}, {len(status['ahead'])} commit(s)"
        review = show_review(title, result, head_sha, args, f"pr-{n}")
        counts = Counter(f.severity for f in result["findings"])
        totals = ", ".join(f"{counts[s]} {s}" for s in SEVERITY_ORDER if counts[s]) or "no findings"

        if review["_clean"] and args.skip_clean:
            print("\nlf_review_bot: no comments, so nothing posted (--skip-clean)")
            notify.finish("✅ No comments on this change, so no review was posted")
            return 0
        if not args.yes:
            print(f"\nlf_review_bot: dry run; nothing posted. Add --yes to post this review to {repo}#{n}.")
            return 0
        if not token:
            print("lf_review_bot: set GITHUB_TOKEN to post", file=sys.stderr)
            return 1
        notify.step("post", "⏳ Posting the review")
        try:
            out = post_review(repo, n, token, review)
        except RuntimeError as exc:
            print(f"lf_review_bot: could not post the review: {exc}", file=sys.stderr)
            notify.fail(f"❌ Could not post the review: {str(exc)[:200]}")
            return 1
    except (SystemExit, KeyboardInterrupt):
        notify.fail("⏹️ Cancelled: a newer push or a manual cancel stopped this run")
        raise
    except BaseException as exc:
        notify.fail(f"❌ {type(exc).__name__}: {str(exc)[:200]}")
        raise
    url = out.get("html_url")
    notify.step("post", f"✅ Review posted: {totals}" + (f" · [see the review]({url})" if url else ""), send=False)
    ready = result["readiness"]
    notify.finish(f"✅ Done. Merge readiness **{ready['score']}/100** ({ready['band']}); "
                  f"{len(review['comments'])} inline comment(s) in the review below")
    print(f"\nlf_review_bot: posted {url}")
    return 0


CREDS_FILE = Path(os.environ.get("LF_REVIEW_CREDS", HERE / ".env"))  # next to this script; .gitignore keeps it out of git


def load_creds(path: Path = CREDS_FILE) -> None:
    """Read KEY=VALUE lines (keys, URLs, defaults) into the environment; a variable already set in the shell wins."""
    if not path.is_file():
        return
    if path.stat().st_mode & 0o077:
        print(f"lf_review_bot: {path} can be read by other users; run: chmod 600 {path}", file=sys.stderr)
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip().strip("\"'")
        if value:
            os.environ.setdefault(key.strip(), value)


def main(argv=None) -> int:
    load_creds()
    args = build_parser().parse_args(argv)
    url, url_env, key_env, _ = OPENAI_SERVICES.get(args.llm, OPENAI_SERVICES["xkiro"])
    if not args.base_url:
        args.base_url = os.environ.get("LF_REVIEW_URL") or os.environ.get(url_env) or url
    args.api_key_env = args.api_key_env or key_env
    args.min_severity = args.min_severity or "warn"
    if args.llm != "off":
        problem = backend_problem(args)
        if problem:
            print(f"lf_review_bot: model review off: {problem}", file=sys.stderr)
            args.llm = "off"
    try:
        return review_pull_request(args) if args.post_pr else review_branch(args)
    except RuntimeError as exc:
        print(f"lf_review_bot: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
