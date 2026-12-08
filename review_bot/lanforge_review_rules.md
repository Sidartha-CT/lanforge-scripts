# LANforge-scripts review rules

These rules come from 871 human review comments on 477 pull requests in
`greearb/lanforge-scripts`. Each rule says what reviewers asked for, why they asked,
and what good code looks like. `lf_review_bot.py` uses this file in two ways:

- **static** rules are also checked by plain code, with no model, so they run fast and give the same result every time.
- **llm** rules need judgment and are checked only when a model is used (`--llm`).
  The whole file is sent to the model as its rule book.

Severity: `block` means reviewers always asked for a change. `warn` means a change was
usually asked for. `info` means reviewers mentioned it but often accepted it ("fine
as is", "no change required").

Each rule ID is stable, so you can switch one off with `--skip LF-P02,LF-L04`.

---

## Commits (C)

### LF-C01 · Commit subject starts with the script name · warn · static
`lf_interop_youtube.py: run the iOS test with the same Python`. 350 of the last 400
commits follow this format. Reviewers asked for this on PRs #61 and #88.
For a change across several scripts, name the main one or the folder (`py-json: ...`).

### LF-C02 · Include a Verified CLI · warn · static
The commit body needs the exact command used to test the change:
```
VERIFIED CLI: python3 lf_interop_youtube.py --mgr 192.168.245.117 --upstream_port 1.1.eth1 --duration 2
```
If the change is to a library (`py-json/`, `lanforge_client/`), give the CLI of a
script that calls it. Source: a-gavin (PR #61, #88: *"Can you please re-submit this
patch with Verified CLI"*), goyalsaurabh06.

### LF-C03 · Sign off the commit · warn · static
Commit with `git commit -s` so the message ends with a `Signed-off-by:` line.

### LF-C04 · One concern per commit · warn · static (heuristic) + llm
Make separate commits for:
- whitespace, import reordering and renames
- `--help` text and argument default changes
- the actual behaviour change

The bot warns when a staged Python file mixes whitespace-only hunks with logic hunks,
or when more than one script under `py-scripts/` is staged. Source: a-gavin (58
comments, e.g. *"If whitespace changes only, please resubmit as separate commit"*),
ct-dylaneskew (PR #72).

### LF-C05 · Short subject, blank line, then detail · warn · static
Keep the subject line under about 100 characters. Put a blank line after it, then the
explanation and the Verified CLI. Long subjects get truncated and clutter the log.
Source: a-gavin (PR #88, #253).

### LF-C06 · The message matches the change · warn · llm
The message should describe what the diff actually does. Don't write "fix X" if the
diff is only reformatting. Source: a-gavin (PR #61: *"is the commit message for this
accurate to the changes here? All I see are whitespace/re-ordering."*).

---

## Python style (P)

### LF-P01 · No parentheses around `if` / `while` conditions · info · static
```python
if (self.debug):        # bad
if self.debug:          # good
```
Source: a-gavin (32 comments, "Unnecessary parentheses").

### LF-P02 · Use the logger, not `print()` · warn · static
New output in `py-scripts/` and `py-json/` should go through `logger.info()`,
`logger.warning()`, `logger.error()` or `logger.debug()`. Logs can be filtered, and
they show up in reports. Source: a-gavin (PR #89, #90: *"Change print to
`logger.warning()` or `logger.error()`"*).

### LF-P03 · No commented-out code; use `logger.debug()` for debug output · warn · static
Delete code that is no longer needed, including commented-out IPs and prints. If
you need debug output, use `logger.debug()`, which can be switched on from the
command line. Commented-out code invites people to edit scripts on customer systems.
Source: a-gavin, goyalsaurabh06, Narayana-CT.

### LF-P04 · Don't silence flake8 · warn · static
Don't add `# flake8: noqa` or `# noqa`. Fix the warning instead. A file-level
`# flake8: noqa` takes the whole file out of linting. Source: a-gavin (33 comments).

### LF-P05 · Use f-strings, and don't mix string formatting styles · info · static
Use `f"--es ssid {cur_ssid}"`. Don't use `"%s" % x` or `"{}".format(x)` in new code.
Source: memnochproxy (PR #219: *"Let's standardise on f-strings, please."*), a-gavin.

### LF-P06 · Keep conditionals short and simple · info · llm
`if self.group_name:` reads better than `if self.group_name is not None:`, unless `0`
or `""` are valid values. Break up very long conditions. Remove an `else` that
follows a `return`. Source: a-gavin (PR #89), memnochproxy.

### LF-P07 · No mutable default arguments · block · static
```python
def __init__(self, sta_list=[]):      # bad: one list shared by every instance
def __init__(self, sta_list=None):    # good
    self.sta_list = sta_list or []
```
Source: a-gavin (PR #82).

### LF-P08 · Small `try` blocks, specific exceptions · warn · static (bare/broad except) + llm
Put only the line that can fail inside `try`. Catch a specific exception. Don't use an
exception from indexing to control the flow of the program: check first, then log
what is missing. Source: a-gavin (PR #82, #92, #132: *"Catching an exception through
indexing failure feels like a cheap hack."*).

### LF-P09 · New functions get a docstring · info · static
Put the docstring below the `def` line, not as a comment above it. Say what the
function does and what it returns, including the return type. Keep it short. One
line is fine for simple helpers. Source: a-gavin (PR #89, #100, #130), tarun-candela
(PR #363: *"rephrase this doc string to single liner to describe the return value"*).

### LF-P10 · Short comments, only where they add something · warn · static (long blocks) + llm
Use a one-line comment for a simple line of code. Don't add large comment blocks,
generic comments ("get stations") or comments that repeat the line above. Explain
*why* the code does something, not *what* it does. Do add a short comment when a
condition is not obvious. Source: haricharan-candela (*"Remove these big comments,
keep it simple one liner"*), Sidartha-CT, goyalsaurabh06.

### LF-P11 · Remove unused code · warn · llm
Remove unused functions, variables and arguments, and code for features that are
gone. Example: Hotspot 2.0 was removed upstream, so code for it is dead. Source:
a-gavin (*"If this is unused, let's just remove it"*), goyalsaurabh06.

### LF-P12 · No `global`, no nested functions · warn · static (`global`) + llm
Use class members or module-level constants instead of `global`. Move inner functions
out to module or class level, and document them. Source: memnochproxy (PR #201, #320).

### LF-P13 · Prefix helpers used only in this script with `_` · info · llm
Example: `_read_groups_file()` (PEP 8). Source: a-gavin (PR #88).

### LF-P14 · Use the standard library · info · llm
`name.removesuffix(".csv")` instead of `name[:-4]`, and `Path.home()` instead of a
fixed home path. Source: a-gavin (PR #82), memnochproxy.

### LF-P15 · Exit with a non-zero code on error · warn · llm
When a script fails, call `exit(1)`, not `exit()` or `exit(0)`, so CI and other
calling scripts can detect the failure. Source: a-gavin (PR #89).

---

## LANforge specifics (L)

### LF-L01 · Library code never exits · block · static
Code in `py-json/` and `lanforge_client/` must not call `exit()`, `sys.exit()` or
`quit()`. Log the error and return it, and let the calling script decide what to do
(including cleanup and report updates). Source: greearb (PR #363: *"Please do reject
any new code that adds exits in the library methods."*).

### LF-L02 · Don't hand-edit generated API code · block · static
`lanforge_client/lanforge_api.py` is generated by the Java GUI
(`make gen_lfjson_lib`), so hand edits are lost when it is regenerated. Put the
change in the hand-written wrapper instead. Source: memnochproxy (PR #293, #320).

### LF-L03 · Reuse existing helpers · warn · static (known duplicates) + llm
Before writing a helper, check whether one exists: `LFCliBase.parse_time()` for
durations, `monitor()` in the L3 CX profile, and existing port and IP resolvers.
Writing a new `duration_to_seconds()` is a known duplicate. Source: memnochproxy,
a-gavin (PR #118), goyalsaurabh06, haricharan-candela.

### LF-L04 · Wait for state, not for time · warn · static (info) + llm
Don't use a bare `time.sleep()` to wait for a CX, port or endpoint. Poll its state
with a timeout, and give a clear error if it never comes up. Name timeouts as
constants (`FOREGROUND_TIMEOUT`) instead of scattering numbers through the code. Put
a comment on any sleep that remains. Source: a-gavin (PR #82: *"What if the endpoint
doesn't start?"*), haricharan-candela (PR #336, #395).

### LF-L05 · No hard-coded IPs, ports or home paths · warn · static
Take the manager IP, ports, radios and SSIDs from arguments. Don't commit `192.168.x.x`
or `/home/lanforge/...` in code. Examples in `--help` text and docstrings are fine.
Source: a-gavin (PR #95), smileyrekiere (PR #82).

### LF-L06 · LANforge CLI semantics · warn · llm
With `set_port`, the `interest` flags choose which settings to apply, and
`current_flags` carries their values. If you put `dhcp` in `interest` with
`current_flags=0`, DHCP is turned **off**. The "consolidated" attenuator API takes
tenths of a dB. Check field names against the LANforge CLI user guide
(`lfcli_ug.php`). Source: haricharan-candela (PR #370), greearb, memnochproxy.

### LF-L07 · CLI usability · warn · static (shebang, help_summary) + llm
- Keep `#!/usr/bin/env python3` as the first line of scripts.
- Keep `--help_summary`.
- Help text should be short and say the unit (seconds, Mbps, dB) and the allowed
  values (`BK, BE, VI, VO`).
- Keep at least one runnable example in the epilog.
- Put help text and default changes in their own commit.

Source: smileyrekiere (PR #33, #88), greearb, tarun-candela, a-gavin (PR #95).

### LF-L08 · Log messages engineers can act on · info · llm
Write one log line per event, with enough detail for an engineer to find the root cause:
which port, CX or station failed, and the value that was wrong. For example,
`logger.error("port %s has no IP after %ss", port, timeout)`. Don't repeat the same message
in several lines, and don't dump stack traces unless debugging is enabled. Think about who
reads the log. Source: greearb (PR #365: *"keep the details in the logging messages… our
engineers can understand root cause"*, overruling a request to strip them), tarun-candela,
abhisheksharma-candela (*"Who are the intended users of these logs?"*).

### LF-L09 · Prove behaviour changes · warn · llm
When a change alters what a function returns, or how it fails, test that path. One
way is to force the failure once and check the caller. Ask for plots or reports
when output changes. Source: Sidartha-CT (PR #311), smileyrekiere.

---

## Branch / PR (B)

These are checked by `--pr-to BRANCH`, which reviews every commit your branch adds on top of BRANCH.

### LF-B01 · Rebase on the target branch before review · warn · static
If the target branch has commits your branch does not, rebase first: `git rebase origin/master`.
The bot predicts conflicts with `git merge-tree` without touching your files, and lists the
files that will conflict. It also lists files that both sides changed, so you can re-test
them. Reviewing after the rebase also catches mistakes made while fixing conflicts.

### LF-B02 · No merge commits in a PR branch · warn · static
Rebase instead of merging the target into your branch. This keeps the history a straight
line of reviewable commits. Source: a-gavin (PR #122: force-push a fixed commit rather than
adding a new one or a duplicate PR).

### LF-B03 · Fold fixup commits into the commit they fix · warn · static
Commits like "fix typo", "address review comments", "wip" or "temp" should be squashed with
`git rebase -i` before the PR is opened, so every commit stands on its own with a proper
message and Verified CLI. Source: a-gavin (PR #61, #122).

---

## Review lenses

When a model is used, it can review from one or more angles. It always reports problems no rule covers
(rule ID `GENERAL`), and with `--rules-mode none` it does a plain code review without this file. Each lens is based on the
issues a group of reviewers raised most. The lenses are not imitations of any
person.

| Lens | Focus | Main rules | Based on comments by |
|---|---|---|---|
| `correctness` | general code review, rule or no rule: bugs, logic errors, edge cases, leaks, races, security | any, or `GENERAL` | none; this is a general code review |
| `hygiene` | commit split, message, lint, whitespace, dead code | C01–C06, P03, P04, P11 | a-gavin, goyalsaurabh06 |
| `readability` | comments, docstrings, naming, short code | P01, P05, P06, P09, P10, P13 | haricharan-candela, tarun-candela, a-gavin |
| `architecture` | library vs script, reuse, generated code, globals | L01, L02, L03, P12, P14 | memnochproxy, greearb, goyalsaurabh06 |
| `usability` | `--help`, examples, log messages for end users | L07, L08, P02, P15 | smileyrekiere, greearb, abhisheksharma-candela |
| `behaviour` | LANforge semantics, waits and timeouts, error paths, testing | L04, L06, L09, P07, P08 | haricharan-candela, greearb, Sidartha-CT |
