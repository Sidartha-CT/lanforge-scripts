# lf_review_bot

Reviews lanforge-scripts commits against the team's review rules
([lanforge_review_rules.md](lanforge_review_rules.md)): fast static checks, plus a model
review on the team's vLLM server.

It does two things:

1. **Before the PR.** It checks every new commit on your branch and tells you if you need to rebase first.
2. **After the PR.** It runs in GitHub Actions on every PR, checks all its commits and posts one
   comment-only review.

It needs only the Python standard library. Keep the files in this folder together, because the
bot reads the rule book from its own folder.

| File | What |
|---|---|
| `lf_review_bot.py` | the bot |
| `lanforge_review_rules.md` | the rule book: every rule, its reasoning and source comments |
| `lf_review_bot.yml` | the GitHub Actions workflow (copy to `.github/workflows/`) |

---

## 1. Before the PR

Run this on your branch, from anywhere in the repo:

```bash
python3 review_bot/lf_review_bot.py --pr-to master --llm vllm
```

- Reviews the commits on your branch that `master` does not have, **the same way the PR review
  does**. It checks the combined diff (what GitHub will show), each commit message and the branch.
  Then one model review reads the whole change.
- Prints each comment under the diff lines it is about, as GitHub shows inline comments, and writes
  the same review as Markdown with ```` ```diff ```` snippets to `review_bot/reports/<branch>.md`. Open it
  in VS Code's Markdown preview. `reports/` is ignored by git.
- If `master` has moved on, it stops and tells you how to rebase. Add `--allow-behind` to review anyway.
- Exits 1 if any finding is `block`, so fix those before you open the PR.

## 2. After the PR (GitHub Actions)

The workflow is in `.github/workflows/lf_review_bot.yml` (template: `review_bot/lf_review_bot.yml`).
On every push to a PR it runs:

```bash
python3 review_bot/lf_review_bot.py --post-pr <PR number> --llm nvidia --yes --report review_bot/reports/pr-<N>.md
```

- It is the same review as `--pr-to`, with the same checks, layout and report, so what you fixed
  before the PR does not come back after it.
- The review is comment-only. It never approves or requests changes. It has inline comments on the
  changed lines and a summary. The same review is on the run's summary page and saved as an artifact.
- While it works, it keeps one **status comment** on the PR up to date, so reviewers know a review is
  coming: ⏳ *review started* → ⏳ *still reviewing* (refreshed every 30 s while the model works) →
  ✅ *review complete* with the totals and a link to the review. It says ❌ when the run fails and ⏹️ when a
  newer push cancels it. `--status-every SECONDS` changes the interval; `--status-every 0` turns it off.
- The model is NVIDIA's `nvidia/nemotron-3.5-lightning-30b-a3b`. To switch service without a code change, set the
  repo variable `LF_REVIEW_LLM` (Settings → Secrets and variables → Actions → Variables), e.g. to `xkiro`.
- It runs on GitHub's own runners (`ubuntu-latest`): NVIDIA and Xkiro are public APIs. Only `--llm vllm` needs a
  self-hosted runner in the lab network, because GitHub cannot reach `10.28.3.173`.

### Keys: GitHub secrets, never the repo

| Name | Where it comes from |
|---|---|
| `NVIDIA_API_KEY` | you add it once: repo **Settings → Secrets and variables → Actions → New repository secret** |
| `XKIRO_API_KEY` | only if `LF_REVIEW_LLM` is `xkiro`; added the same way |
| `GITHUB_TOKEN` | GitHub creates it for each run; the workflow's `permissions:` limit it to reading code and writing PR reviews |

- GitHub masks secret values in logs, and the bot never prints keys.
- **PRs from forks** get no secrets and a read-only `GITHUB_TOKEN`: the bot runs the static checks only
  and cannot post. Do not switch to `pull_request_target` to get around this; that event runs the fork's
  code with your secrets.
- Rotate a key that was pasted into a chat, an issue or a commit: make a new one (build.nvidia.com or Xkiro), update the
  secret, then delete the old key.

To try it by hand first (prints the review, posts nothing):

```bash
python3 review_bot/lf_review_bot.py --post-pr 14 --llm nvidia
```

Add `--yes` with a `GITHUB_TOKEN` that can write to the repo to post the review. Use `--repo OWNER/REPO`
for another repo. The default is `$GITHUB_REPOSITORY`, or else the `origin` remote.

## 3. Options

| Option | What |
|---|---|
| `--pr-to BRANCH` | before the PR: new commits on this branch vs BRANCH |
| `--post-pr N` | after the PR: GitHub PR N (prints; `--yes` posts) |
| `--llm nvidia` | model review on NVIDIA's API (`nvidia/nemotron-3.5-lightning-30b-a3b`); needs `NVIDIA_API_KEY` |
| `--llm vllm` | model review on the team's vLLM server; no key, model picked automatically |
| `--llm xkiro` | model review on Xkiro (free Qwen models); needs `XKIRO_API_KEY` |
| `--llm claude-code` | model review by Claude Code logged in on this machine |
| `--llm off` | static checks only (default) |
| `--url URL` / `--model NAME` | another server or model, e.g. `--llm nvidia --model nvidia/nemotron-3-ultra-550b-a55b` |
| `--min-severity info` | show everything; default `warn` shows `warn` and `block` |
| `--report FILE` | where to write the Markdown review (default `review_bot/reports/<branch>.md` or `pr-<N>.md`; `none` to skip) |

## 4. Credentials and defaults

Put keys, URLs and your default model in `review_bot/.env`, next to the bot. This folder's
`.gitignore` keeps `.env` out of git, so your keys are never pushed. To use another file, set
`LF_REVIEW_CREDS=/path/file`.

```bash
# KEY=VALUE, one per line; a variable already exported in your shell wins
LF_REVIEW_LLM=vllm             # default --llm
LF_REVIEW_URL=                 # another vLLM / OpenAI-style server
VLLM_API_KEY=                  # only if your vLLM server needs one
NVIDIA_API_KEY=                # --llm nvidia
XKIRO_API_KEY=                 # --llm xkiro
ANTHROPIC_API_KEY=             # --llm anthropic (or `ant auth login`)
OLLAMA_HOST=                   # --llm ollama, default http://localhost:11434
GITHUB_TOKEN=                  # --post-pr --yes from your machine
```

Run `chmod 600 review_bot/.env`; the bot warns if other users can read the file.
Claude Code needs no key here: log in once by running `claude`. GitHub Actions needs no file at all.

## 5. The static checks

These run on every review, model or not. Severity decides what happens:

- `block`: must be fixed before the PR (`--pr-to` exits 1)
- `warn`: a change reviewers usually ask for
- `info`: a nit; hidden by default in `--pr-to` mode

| Rule | Severity | Fires when an added line… |
|---|---|---|
| LF-P07 | block | has a mutable default argument in a `def` signature: `x=[]`, `{}`, `list()`, `dict()`, `set()` |
| LF-L01 | block | calls `exit()`, `sys.exit()`, `quit()` or `os._exit()` in `py-json/` or `lanforge_client/`, outside a main block |
| LF-L02 | block | is in `lanforge_client/lanforge_api.py`, which is generated by the GUI |
| LF-P02 | warn | starts with `print(` |
| LF-P03 | warn | is a comment that is really code (`# self.x = 1`, `# print(...)`) |
| LF-P04 | warn | contains `# noqa` or `# flake8: noqa` |
| LF-P08 | warn / info | is a bare `except:` (warn), or `except Exception` / `BaseException` (info) |
| LF-P10 | warn | is the 6th comment line in a row (a large comment block) |
| LF-P12 | warn | is a `global` statement |
| LF-L03 | warn | defines `duration_to_seconds()` or a similar helper (use `LFCliBase.parse_time()`) |
| LF-L05 | warn | has a whole string that is an IP (`"192.168.1.5"`) or a `/home/...` path, as a value or argument |
| LF-L07 | warn | is in a new runnable `py-scripts/` script without `#!/usr/bin/env python3`, or removes `--help_summary` |
| LF-C04 | warn / info | is in a file that mixes whitespace-only hunks with logic hunks (warn); or the commit changes several `py-scripts/` scripts (info) |
| LF-P01 | info | is `if (...):` / `while (...):` where the parentheses wrap the whole condition |
| LF-P05 | info | uses `"..." % x` or `"...".format()` instead of an f-string |
| LF-P09 | info | defines a new function (not `__dunder__`) with no docstring |
| LF-L04 | info | calls `sleep()` or `time.sleep()` |

Commit message checks run on every commit, in both modes:

| Rule | Severity | Fires when the message… |
|---|---|---|
| LF-C01 | warn | subject doesn't start with a script, file or folder name and `:`. The name can be written with or without `.py`. `Revert`/`Merge` subjects are skipped |
| LF-C02 | warn | has no `VERIFIED CLI` line, and the commit changes `.py`, `.pl`, `.sh` or `.pm` files |
| LF-C03 | warn | has no `Signed-off-by:` line |
| LF-C05 | warn | subject is over 100 characters, or the second line isn't blank |

Branch checks, in both modes:

| Rule | Severity | Fires when… |
|---|---|---|
| LF-B01 | warn | the branch is behind the target. `--pr-to` stops with rebase advice (`--allow-behind` reviews anyway); `--post-pr` reports it |
| LF-B02 | warn | the branch contains a merge commit |
| LF-B03 | warn | a commit subject looks like a fixup: `fixup!`, `squash!`, `wip`, `temp`, `fix typo`, `address review comments`, … |

The model also checks the rules that need judgement: C06, P06, P11, P13–P15 and
L06–L09. The rule book has the reasoning and the source comments for every rule.

### Merge readiness score

Every review starts with a score from 0 to 100 for how ready the change is to merge. It shows in the
terminal, the Markdown report, the PR review and the PR status comment, and as `merge_readiness` in
`--json` output.

The score comes from the static checks only: the diff, the commit messages and the branch. The model's
findings change from run to run, so they are listed beside the score and never move it. The same change
always gets the same score, before the PR and after it.

| Severity | First finding of a rule | Each repeat of that rule | Most a rule can cost |
|---|---|---|---|
| block | −30 | −5 | −40 |
| warn | −6 | −2 | −12 |
| info | −1 | −1 | −3 |

Points come off per rule, not per line. That way, a large PR with five `print()` calls doesn't score lower
than a small PR with one real problem. Any `block` finding caps the score at 49.

| Score | Label |
|---|---|
| 90–100 | Ready to merge |
| 70–89 | Small fixes needed |
| 50–69 | Needs work |
| 0–49 | Major rework, or "Blocked until the block findings are fixed" when there is a `block` |

The review lists the rules that cost the most points, so the author knows what to fix first. `--skip`
removes a rule from the score as well as from the review. The weights are `READINESS_COST` in
`lf_review_bot.py`.

## 6. Troubleshooting

- **`model review off: ...`** The model could not be used, so only the static checks ran. Check that
  `curl http://10.28.3.173:8000/v1/models` answers.
- **`GITHUB_TOKEN was rejected (401)`** The token is expired or revoked. The PR is still read
  (if it is public), but nothing can be posted.
- **To change a rule**, edit `lanforge_review_rules.md` (the model reads it) and, for static
  checks, `check_python` in `lf_review_bot.py`.
