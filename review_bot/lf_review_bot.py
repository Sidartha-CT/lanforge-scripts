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

    # model: --llm vllm (the team's server, no key) | claude-code | off (static checks only)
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
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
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
                    "rule_id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["block", "warn", "info"]},
                    "lens": {"type": "string"},
                    "message": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["file", "line", "rule_id", "severity", "lens", "message", "suggestion"],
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


# ------------------------ >8 ------------------------")[0]
    return "\n".join(line for line in text.splitlines() if not line.startswith("#")).strip()


# --------------------------------------------------------------------- static checks

COND_RE = re.compile(r"^\s*(?:if|elif|while)\s*(\(.*\))\s*:\s*(?:#.*)?$")
COMMENTED_CODE_RE = re.compile(
    r"^(print\(|logger\.\w+\(|logging\.\w+\(|self\.[\w.]+\s*(=|\()|[\w.\[\]'\"]+\s*=\s*[^=\s]|"
    r"(if|elif|while) .+:$|else:$|for .+ in .+:$|return\s*$|return\s+[\w.\[\]()'\"]+$|import \w|"
    r"from [\w.]+ import|def \w+\(|class \w+[(:]|time\.sleep\(|exit\(|try:$|except\b.*:$|\w+\(.*\)$)")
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


def check_python(f: FileDiff, findings: list) -> None:
    add = f.added
    if not add:
        return
    in_lib = f.path.startswith(LIB_PREFIXES)
    main_lines = _main_block_lines(f.content)
    str_lines = _string_lines(f.content)

    def report(line, rule, sev, msg, fix=""):
        findings.append(Finding(f.path, line, rule, sev, msg, fix))

    # LF-C04: whitespace-only hunks mixed with logic hunks
    ws = [h for h in f.hunks if h.whitespace_only()]
    logic = [h for h in f.hunks if (h.added or h.removed) and not h.whitespace_only()]
    if ws and logic:
        report(ws[0].added[0][0] if ws[0].added else ws[0].new_start, "LF-C04", "warn",
               f"{len(ws)} whitespace-only hunk(s) mixed with {len(logic)} logic hunk(s) in this file",
               "commit the whitespace/formatting changes separately (git add -p)")

    comment_run, run_start = 0, 0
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
                report(run_start, "LF-P10", "warn", "large comment block (6+ lines) added",
                       "keep comments to a line or two; explain why, not what")
            if not COMMENT_SKIP_RE.match(stripped) and body and _is_code(body):
                report(n, "LF-P03", "warn", f"commented-out code: `{stripped[:60]}`",
                       "delete it, or use logger.debug() for debug output")
        else:
            comment_run, run_start = 0, 0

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
                   "catch the specific exception and keep the try block small")
        elif BROAD_EXCEPT_RE.match(code):
            report(n, "LF-P08", "info", "catching a broad Exception", "catch the specific exception you expect")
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
                       "default to None and create the list/dict inside the function")
            pending_sig = not code.rstrip().endswith(":")
        if dm and not dm.group(2).startswith("__") and not _has_docstring(f.content, n):
            report(n, "LF-P09", "info", f"new function `{dm.group(2)}()` has no docstring",
                   "add a short docstring below the def: what it does and what it returns")

    # LF-L07: script shebang and --help_summary
    runnable = any(t.startswith("if __name__") for t in f.content)
    if f.status == "A" and f.path.startswith("py-scripts/") and "/tests/" not in f.path and runnable \
            and not f.content[0].startswith("#!/usr/bin/env python3"):
        report(1, "LF-L07", "warn", "new script does not start with #!/usr/bin/env python3")
    removed = " ".join(t for h in f.hunks for t in h.removed)
    if "help_summary" in removed and not any("help_summary" in t for _, t in add):
        report(f.hunks[0].new_start, "LF-L07", "warn", "--help_summary was removed", "keep --help_summary")


def static_review(files: list, message: str | None) -> list:
    findings = []
    for f in files:
        if f.path in GENERATED_FILES:
            findings.append(Finding(f.path, f.hunks[0].new_start if f.hunks else 1, "LF-L02", "block",
                                    "this file is generated by the LANforge GUI; edits are lost on regeneration",
                                    "put the change in the hand-written wrapper instead"))
        if f.path.endswith(".py"):
            check_python(f, findings)
    scripts = sorted({f.path for f in files if f.path.startswith("py-scripts/") and f.path.endswith(".py")})
    if len(scripts) > 1:
        findings.append(Finding(scripts[0], 1, "LF-C04", "info",
                                f"{len(scripts)} scripts in one commit: {', '.join(Path(s).name for s in scripts)}",
                                "use one commit per script unless they must change together"))
    if message is not None:
        findings.extend(check_message(message, files))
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
    user = (f"Commit message:\n{message.strip() if message else '(not written yet)'}\n\n"
            f"Static checker already reported:\n{already}\n\n"
            f"Change (new line numbers on the left):\n{files}")
    return system, user


def _http_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}: {exc.read().decode(errors='replace')[:300]}")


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


def call_openai_compat(system, user, args, attempt=1) -> dict:
    """Any OpenAI-compatible chat service: Xkiro (free Qwen model) or a vLLM server (--llm vllm)."""
    key = os.environ.get(args.api_key_env) or ("none" if args.llm == "vllm" else "")
    if not key:
        raise RuntimeError(f"set {args.api_key_env} to your API key")
    if args.llm == "vllm" and not args.model:  # use whatever model the server is serving
        req = urllib.request.Request(args.base_url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            args.model = json.load(resp)["data"][0]["id"]
    body = {
        "model": args.model or "qwen/qwen3-coder-plus:free",
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "temperature": 0.1 if attempt == 1 else 0.3,  # a different request on retry skips a cached bad answer
    }
    out = _http_json(args.base_url.rstrip("/") + "/chat/completions", body,
                     {"Authorization": f"Bearer {key}"}, args.timeout)
    return _parse_json(out["choices"][0]["message"]["content"])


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
    "openai-compat": call_openai_compat,
    "ollama": call_ollama,
}


def backend_problem(args) -> str:
    """Why the chosen model backend cannot run, or "" if it looks ready. Checked once per run."""
    if args.llm in ("xkiro", "openai-compat") and not os.environ.get(args.api_key_env):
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
        findings.append(Finding(path, line, str(item.get("rule_id") or "GENERAL"),
                                sev if sev in SEVERITY_ORDER else "info", str(item.get("message", "")).strip(),
                                str(item.get("suggestion", "")).strip(), source=args.llm,
                                lens=str(item.get("lens", ""))))
    return findings, str(data.get("summary", "")).strip(), [str(i) for i in data.get("improvements") or []], elapsed


# ---------------------------------------------------------------------------- output

def _color(enabled):
    codes = {"block": "\033[1;31m", "warn": "\033[33m", "info": "\033[36m", "dim": "\033[2m", "bold": "\033[1m"}

    def paint(kind, text):
        return f"{codes[kind]}{text}\033[0m" if enabled else text
    return paint


def print_report(findings, skipped_rules, summary, improvements, args, out=sys.stdout,
                 heading="lf_review_bot") -> None:
    paint = _color(out.isatty() and not os.environ.get("NO_COLOR"))
    findings = [f for f in findings if f.rule_id not in skipped_rules]
    counts = Counter(f.severity for f in findings)
    floor = SEVERITY_ORDER[getattr(args, "min_severity", None) or "info"]
    hidden = Counter(f.rule_id for f in findings if SEVERITY_ORDER[f.severity] > floor)
    findings = [f for f in findings if SEVERITY_ORDER[f.severity] <= floor]
    title = f"{heading}: " + (", ".join(f"{counts[s]} {s}" for s in SEVERITY_ORDER if counts[s]) or "no findings")
    print(paint("bold", title), file=out)
    by_file = defaultdict(list)
    for f in findings:
        by_file[f.file].append(f)
    for path in sorted(by_file, key=lambda p: (p != "COMMIT_MSG", p)):
        print(f"\n{paint('bold', path)}", file=out)
        groups = defaultdict(list)
        for f in sorted(by_file[path], key=lambda x: (SEVERITY_ORDER[x.severity], x.line)):
            groups[(f.rule_id, f.source, f.message if f.source != "static" else f.message.split("`")[0])].append(f)
        for (rule, source, _), items in groups.items():
            shown = items if args.verbose else items[:3]
            for f in shown:
                where = "" if path == "COMMIT_MSG" else f"L{f.line:<5}"
                tag = paint(f.severity, f"[{f.severity.upper()}]")
                src = "" if source == "static" else paint("dim", f" ({source}{'/' + f.lens if f.lens else ''})")
                print(f"  {where}{tag} {rule} {f.message}{src}", file=out)
                if f.suggestion:
                    print(f"         {paint('dim', 'fix: ' + f.suggestion)}", file=out)
            if len(items) > len(shown):
                more = ", ".join(str(f.line) for f in items[len(shown):][:15])
                print(f"         {paint('dim', f'... {len(items) - len(shown)} more on lines {more}')}", file=out)
    if hidden:
        parts = ", ".join(f"{rule} x{n}" for rule, n in hidden.most_common())
        print(paint("dim", f"  ({sum(hidden.values())} lower-severity hidden: {parts}; "
                           f"show with --min-severity info)"), file=out)
    if summary:
        print(f"\n{paint('bold', 'Model summary:')} {summary}", file=out)
    if improvements:
        print(paint("bold", "Suggested improvements:"), file=out)
        for item in improvements:
            print(f"  - {item}", file=out)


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
                   help="who does the model review: claude-code, vllm, xkiro, anthropic, ollama, or off "
                        "(static checks only, the default; or $LF_REVIEW_LLM)")
    m.add_argument("--model", help="model name (default: the backend's default; vllm: the model the server runs)")
    m.add_argument("--url", dest="base_url",
                   help=f"server for vllm/xkiro (default: $LF_REVIEW_URL, else {VLLM_URL} for vllm)")
    p.add_argument("--min-severity", choices=["block", "warn", "info"],
                   help="lowest severity to show: block, warn (default for PRs) or info (everything)")
    # advanced: still work, hidden from --help to keep it short
    p.add_argument("--allow-behind", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-fetch", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--max-commits", type=int, default=30, help=argparse.SUPPRESS)
    p.add_argument("--llm-scope", choices=["commits", "combined"], default="commits", help=argparse.SUPPRESS)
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
    p.add_argument("-v", "--verbose", action="store_true", help=argparse.SUPPRESS)
    return p


def review_change(files, message, args, rev=None, base=None) -> tuple:
    """Static checks plus the optional model review for one change. Returns (findings, summary, improvements)."""
    findings = static_review(files, message)
    summary, improvements = "", []
    if args.llm != "off" and files:
        ctx_files = load_change(rev, context=10, base=base, paths=args.paths)[0]
        static_keys = {(f.file, f.line, f.rule_id) for f in findings}
        summaries = []
        for label in ["model review"]:
            print(f"lf_review_bot: asking {args.llm} for the {label}...", file=sys.stderr)
            try:
                llm_findings, summ, impr, secs = llm_review(ctx_files, message, findings, args)
                print(f"lf_review_bot: {label} done in {secs:.0f}s", file=sys.stderr)
                findings += [f for f in llm_findings if (f.file, f.line, f.rule_id) not in static_keys]
                summaries.append(f"{label}: {summ}" if summ else "")
                improvements += impr
            except Exception as exc:  # the model is optional: never let it break a commit
                print(f"lf_review_bot: {label} skipped ({exc})", file=sys.stderr)
        summary = "\n".join(x for x in summaries if x)
    skipped = {r.strip() for r in args.skip.split(",") if r.strip()}
    return [f for f in findings if f.rule_id not in skipped], summary, improvements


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


def branch_status(target: str) -> dict:
    """How HEAD relates to TARGET: commits ahead/behind, merge commits, predicted rebase conflicts."""
    base = git("merge-base", "HEAD", target).strip()
    status = {
        "base": base,
        "ahead": git("rev-list", "--reverse", "--no-merges", f"{target}..HEAD").split(),
        "merges": git("rev-list", "--merges", f"{target}..HEAD").split(),
        "behind": int(git("rev-list", "--count", f"HEAD..{target}").strip() or 0),
        "conflicts": [],
        "overlap": [],
    }
    if status["behind"]:
        theirs = set(git("diff", "--name-only", base, target).split())
        ours = set(git("diff", "--name-only", base, "HEAD").split())
        status["overlap"] = sorted(theirs & ours)
        proc = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", target, "HEAD"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if proc.returncode == 1:  # 1 = conflicts; first line is the tree id, then the conflicted paths
            status["conflicts"] = sorted({line for line in proc.stdout.splitlines()[1:] if line.strip()})
    return status


FIXUP_RE = re.compile(r"^(fixup!|squash!|amend!|wip\b|temp\b|tmp\b|test\b$|minor\b|fix typo|typo\b|"
                      r"address(ed)? (review )?comments?|review comments?|update\b$|changes\b$)", re.I)


def branch_findings(status: dict, target: str) -> list:
    out = []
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


def review_branch(args) -> int:
    """Review every commit on this branch that TARGET does not have, after checking rebase status."""
    paint = _color(sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
    target = resolve_target(args.pr, fetch=not args.no_fetch)
    status = branch_status(target)
    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    commits = status["ahead"]
    print(paint("bold", f"lf_review_bot: {branch} vs {target}: {len(commits)} commit(s) to review, "
                        f"{status['behind']} behind, merge base {status['base'][:9]}"))

    if status["behind"]:
        print_rebase_advice(status, target, paint)
        if not args.allow_behind:
            print("\nStopped before reviewing. Rebase first, or pass --allow-behind to review anyway.")
            return 1
    if not commits:
        print(f"lf_review_bot: nothing to review; HEAD has no commits that {target} lacks")
        return 0
    if len(commits) > args.max_commits:
        print(f"lf_review_bot: {len(commits)} commits; reviewing the last {args.max_commits} (--max-commits)")
        commits = commits[-args.max_commits:]

    all_findings, report = branch_findings(status, target), []
    if all_findings:
        print_report(all_findings, set(), "", [], args, heading="\nbranch")
    for i, sha in enumerate(commits, 1):
        files, message = load_change(sha, context=3, paths=args.paths)
        if args.llm_scope == "combined":
            findings, summary, improvements = review_change(files, message, argparse.Namespace(
                **{**vars(args), "llm": "off"}), rev=sha)
        else:
            findings, summary, improvements = review_change(files, message, args, rev=sha)
        all_findings += findings
        subject = (message or "").splitlines()[0] if message else ""
        report.append({"commit": sha, "subject": subject, "findings": [asdict(f) for f in findings],
                       "summary": summary, "improvements": improvements})
        if not args.json:
            print(paint("bold", f"\n[{i}/{len(commits)}] {sha[:9]} {subject}"))
            print_report(findings, set(), summary, improvements, args, heading="  review")

    if args.llm_scope == "combined" and args.llm != "off":
        messages = "\n\n".join(git("log", "-1", "--format=%h %B", sha).strip() for sha in commits)
        files = load_change("HEAD", context=3, base=status["base"], paths=args.paths)[0]
        findings, summary, improvements = review_change(
            files, messages, args, rev="HEAD", base=status["base"]) if files else ([], "", [])
        findings = [f for f in findings if f.source != "static"]  # static ran per commit already
        all_findings += findings
        report.append({"commit": "combined", "subject": messages[:200], "findings": [asdict(f) for f in findings],
                       "summary": summary, "improvements": improvements})
        if not args.json:
            print(paint("bold", f"\n[whole branch] model review of {status['base'][:9]}..HEAD"))
            print_report(findings, set(), summary, improvements, args, heading="  review")

    if args.json:
        print(json.dumps({"branch": branch, "target": target, "status": status, "commits": report}, indent=2))
    counts = Counter(f.severity for f in all_findings)
    print(paint("bold", f"\nlf_review_bot: {len(commits)} commit(s) reviewed: "
                        + (", ".join(f"{counts[s]} {s}" for s in SEVERITY_ORDER if counts[s]) or "no findings")))
    failing = failing_findings(all_findings, args)
    if failing:
        print(f"lf_review_bot: {len(failing)} finding(s) at '{args.fail_on}' or worse; fix before opening the PR.")
        return 1
    return 0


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


def build_github_review(target, findings, summary, improvements, valid_lines, head_sha, args) -> dict:
    label = "lf-review-bot" if target == "model" else f"{target}-review"
    if target == "model":
        note = (f"_Automated review: static checks from the lanforge-scripts rule book"
                f"{f' plus a model review ({args.llm})' if args.llm != 'off' else ''}. Advice only; "
                "people make the decision._")
    floor = SEVERITY_ORDER[args.min_severity]
    shown = [f for f in findings if SEVERITY_ORDER[f.severity] <= floor]
    hidden = len(findings) - len(shown)
    inline = [f for f in shown if (f.file, f.line) in valid_lines][:args.max_comments]
    other = [f for f in shown if f not in inline]

    parts = [f"### 🤖 {label}", note]
    if not shown:
        parts.append("No comments on this PR.")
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
        parts.append(f"<sub>{hidden} lower-severity finding(s) not shown.</sub>")
    comments = [{"path": f.file, "line": f.line, "side": "RIGHT",
                 "body": _no_mentions(f"**{label}** · `{f.rule_id}` · {f.severity}\n\n{f.message}"
                                      + (f"\n\n**Suggestion:** {f.suggestion}" if f.suggestion else ""))}
                for f in inline]
    return {"commit_id": head_sha, "event": "COMMENT", "body": _no_mentions("\n\n".join(parts)),
            "comments": comments, "_label": label, "_clean": not shown}


def post_review(repo: str, n: int, token: str, review: dict) -> dict:
    """POST one review. If GitHub rejects an inline position (HTTP 422), move the comments into the body."""
    review = {k: v for k, v in review.items() if not k.startswith("_")}
    try:
        return github("POST", f"/repos/{repo}/pulls/{n}/reviews", token, review)
    except RuntimeError as exc:
        if "HTTP 422" not in str(exc) or not review["comments"]:
            raise
    extra = "\n".join(f"- `{c['path']}:{c['line']}` " + c["body"].replace("\n\n", " ") for c in review["comments"])
    review = {**review, "comments": [], "body": review["body"] + "\n\n**Line comments**\n" + extra}
    return github("POST", f"/repos/{repo}/pulls/{n}/reviews", token, review)


def ask_reviewers(targets, ctx, pr_text, static, args) -> dict:
    """Ask the model for each reviewer, up to --jobs at a time, printing progress as it goes.

    Returns {target: (findings, summary, improvements)} on success, or {target: "failed"/"was not run"}.
    """
    answers, running, lock, stop = {}, {}, threading.Lock(), threading.Event()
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
            return target, "failed"
        finally:
            with lock:
                running.pop(target, None)

    def heartbeat():
        while not stop.wait(20):
            with lock:
                now = time.monotonic()
                busy = ", ".join(f"{label(t)} {now - t0:.0f}s" for t, t0 in running.items())
            if busy:
                print(f"lf_review_bot: still working: {busy}", file=sys.stderr)

    jobs = len(targets)
    if jobs > 1:
        print(f"lf_review_bot: {len(targets)} reviewer(s), {jobs} at a time", file=sys.stderr)
    beat = threading.Thread(target=heartbeat, daemon=True)
    beat.start()
    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            answers = dict(pool.map(one, targets))
    finally:
        stop.set()
    return answers


def review_pull_request(args) -> int:
    """Review GitHub PR N the way GitHub shows it, and post one comment-only review per reviewer."""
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
    base = git("merge-base", f"refs/lf-review/pr-{n}-base", head_sha).strip()
    files = load_change(head_sha, context=3, base=base, paths=args.paths)[0]
    valid_lines = {(f.path, num) for f in files for h in f.hunks for _, num, _ in h.lines if num is not None}

    commits = git("rev-list", "--reverse", "--no-merges", f"{base}..{head_sha}").split()
    static = static_review(files, None)
    log_lines = []
    for sha in commits:
        message = git("log", "-1", "--format=%B", sha)
        log_lines.append(f"{sha[:9]} {message.strip()}")
        for f in check_message(message, load_change(sha, context=0)[0]):
            f.message = f"commit {sha[:9]}: {f.message}"
            static.append(f)
    skipped = {r.strip() for r in args.skip.split(",") if r.strip()}
    static = [f for f in static if f.rule_id not in skipped]
    pr_text = (f"Pull request #{n}: {pr['title']}\n\n{(pr.get('body') or '').strip()}\n\n"
               "Commits:\n" + "\n\n".join(log_lines))

    targets = ["model"]
    ctx = load_change(head_sha, context=10, base=base, paths=args.paths)[0]
    static_keys = {(f.file, f.line, f.rule_id) for f in static}
    answers = ask_reviewers(targets, ctx, pr_text, static, args) if args.llm != "off" else {}
    reviews = []
    for target in targets:
        found, summary, improvements = [], "", []
        if args.llm != "off":
            answer = answers[target]
            if isinstance(answer, str):  # why it failed or was not asked
                if target != "model":
                    continue
                summary = f"The {args.llm} model review {answer}, so this review has the static checks only."
            else:
                found, summary, improvements = answer
        found = [f for f in found if (f.file, f.line, f.rule_id) not in static_keys and f.rule_id not in skipped]
        if target == "model":
            found = static + found
        reviews.append(build_github_review(target, found, summary, improvements, valid_lines, head_sha, args))

    if args.save_reviews:
        Path(args.save_reviews).write_text(json.dumps(
            {"repo": repo, "pr": n, "title": pr["title"], "head_sha": head_sha, "url": pr["html_url"],
             "reviews": reviews}, indent=2))
        print(f"lf_review_bot: saved {len(reviews)} review(s) to {args.save_reviews}", file=sys.stderr)
    posted = 0
    for review in [dict(r) for r in reviews]:
        label = review.pop("_label")
        clean = review.pop("_clean")
        print(f"\n===== {label}: {len(review['comments'])} inline comment(s)"
              f"{' (clean)' if clean else ''}")
        print("\n".join("  " + line for line in review["body"].splitlines()))
        for c in review["comments"]:
            print(f"  --- {c['path']}:{c['line']}\n" + "\n".join("    " + x for x in c["body"].splitlines()))
        if clean and args.skip_clean:
            print("  (clean, not posted: --skip-clean)")
            continue
        if not args.yes:
            continue
        if not token:
            print("lf_review_bot: set GITHUB_TOKEN to post", file=sys.stderr)
            return 1
        try:
            out = post_review(repo, n, token, review)
        except RuntimeError as exc:
            print(f"lf_review_bot: could not post {label}: {exc}", file=sys.stderr)
            continue
        posted += 1
        print(f"  posted: {out.get('html_url')}")
    if not args.yes:
        print(f"\nlf_review_bot: dry run; nothing posted. Add --yes to post {len(reviews)} review(s) to {repo}#{n}.")
    else:
        print(f"\nlf_review_bot: posted {posted} review(s) to https://github.com/{repo}/pull/{n}")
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
    if not args.base_url:
        args.base_url = os.environ.get("LF_REVIEW_URL") or (
            VLLM_URL if args.llm == "vllm" else os.environ.get("XKIRO_BASE_URL", "https://api.xkiro.com/v1"))
    args.api_key_env = args.api_key_env or ("VLLM_API_KEY" if args.llm == "vllm" else "XKIRO_API_KEY")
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
