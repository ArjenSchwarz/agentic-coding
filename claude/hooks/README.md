# Hooks

Claude Code [hooks](https://docs.anthropic.com/en/docs/claude-code/hooks) that run automatically during tool use. These are synced to `~/.claude/hooks/` by `scripts/sync-claude.sh` so they apply globally across all projects.

## Setup

Hooks are registered in each project's `.claude/settings.json` under the `hooks` key. The hook commands reference `~/.claude/hooks/` (the symlinked location) so they work in any project directory.

Example `.claude/settings.json` entry:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.claude/hooks/no-push-main.py"
          }
        ]
      }
    ]
  }
}
```

## Available Hooks

### no-push-main.py

A `PreToolUse` hook that protects `main`/`master` branches from accidental modification. Covers pushes, history rewrites, destructive operations, and branch manipulation.

**Push protection:**

| Command | Reason |
|---|---|
| `git push origin main` | Direct push to protected branch |
| `git push` (while on main) | Implicit push to protected branch |
| `git push --force origin main` | Force push to protected branch |
| `git push -f` (while on main) | Force push while on protected branch |
| `git push --force-with-lease origin main` | Force-with-lease to protected branch |
| `git push -u origin main` | Push with upstream set to protected branch |
| `git push origin feature:main` | Refspec targeting protected branch |
| `git push origin +main` | Force push via `+` refspec |
| `git push origin HEAD:refs/heads/main` | Fully-qualified refspec targeting protected branch |
| `git push origin HEAD` (while on main) | `HEAD` resolves to the protected branch |
| `git push --mirror origin` | Rewrites every remote ref, including protected branches |
| `git push --all origin` | Pushes every local branch, including protected ones |
| `git push --delete origin main` | Deleting remote protected branch |
| `git push origin :main` | Deleting remote protected branch (refspec) |

**History rewrite protection** (while on main/master):

| Command | Reason |
|---|---|
| `git reset --hard` | Moves branch pointer back, loses commits |
| `git rebase` | Rewrites commit history |
| `git commit --amend` | Rewrites the last commit |

**Destructive operation protection** (while on main/master):

| Command | Reason |
|---|---|
| `git checkout .` / `git checkout -- .` | Discards uncommitted changes |
| `git restore .` / `git restore --staged .` | Discards uncommitted changes |
| `git clean -f` | Deletes untracked files permanently |

**Branch manipulation protection:**

| Command | Reason |
|---|---|
| `git branch -D main` | Deletes the local protected branch |
| `git branch -f main <ref>` | Force-moves the protected branch pointer |

**GitHub CLI (`gh`) protection:**

| Command | Reason |
|---|---|
| `gh repo delete` | Deletes the repository |
| `gh repo edit --default-branch` | Changes the default branch |
| `gh repo sync --force --branch main` | Force-syncs protected branch |
| `gh pr merge --admin` | Merges PR bypassing required checks |
| `gh api -X DELETE .../git/refs/heads/main` | Deletes protected branch via API |
| `gh api -X PATCH .../git/refs/heads/main` | Force-updates protected ref via API |
| `gh api -X DELETE .../branches/main/protection` | Removes branch protection rules |
| `gh api -X DELETE .../rulesets/<id>` | Deletes repository rulesets |
| `gh api .../refs/heads/main -f sha=...` | Implicit POST updating protected ref |
| `gh api --input file .../refs/heads/main` | Mutating call via input file |
| `gh api graphql -f query='mutation...' .../refs/heads/main` | GraphQL mutation targeting protected ref |

**Allowed actions:**

- `git push origin feature-branch` — pushes to non-protected branches
- `git push --force origin feature-x` — force pushes to non-protected branches
- `git reset --soft` — safe resets on any branch
- `git commit -m "message"` — normal commits (only `--amend` is blocked)
- `git branch -D feature-x` — deleting non-protected branches
- `git clean -n` — dry-run clean (only `-f` is blocked)
- `gh pr merge 42 --squash` — normal PR merges (only `--admin` is blocked)
- `gh pr list`, `gh pr view` — read-only gh commands
- `gh api -X GET .../refs/heads/main` — read-only API calls
- Any non-git/gh command

**How it works:**

The hook receives tool input as JSON on stdin. It checks the command against five categories: git pushes, history rewrites, destructive operations, branch manipulation, and gh CLI commands. For git commands that don't name a branch explicitly, it checks the current branch via `git rev-parse`. For `gh api` calls, it detects mutating intent via HTTP method (`-X DELETE/PATCH/PUT/POST`), field flags (`-f`/`-F`), `--input`, or GraphQL mutations, and blocks those targeting protected branch refs. If blocked, it exits non-zero with a message on stderr, which Claude sees and respects.

**Which directory a git command runs in:**

Some checks depend on the current branch: a bare `git push`, a push of `HEAD`, `rebase`, `reset --hard`, `commit --amend` and the destructive operations. The branch is read from the directory the git command runs in. The hook decides that directory in one of two ways.

*Tier A: a plain chain.* The whole command must be simple commands joined only by `&&`, with nothing for the shell to expand:

- no `;`, `||`, `|`, `&`, redirections, subshells, braces, comments, backslashes, `$`, backticks, heredocs, or newlines outside quotes;
- every word is either bare safe characters (letters, digits and `_ . / : @ % + , = ~ -`), a single-quoted string, or a double-quoted string without `\`, `$` or a backtick. A quoted string may span lines, and a word is one piece (`a"b"` is not plain);
- the first word of each command is unquoted, has no `=` (so no `VAR=x cmd`), and is not a shell word that can change the directory or shell state or run another command line: `builtin`, `command`, `eval`, `exec`, `source`, `.`, `time`, `pushd`, `popd`, `export`, `unset`, `env`, `sudo`, `bash`, `sh`, `zsh` and similar (`_NOT_PLAIN` in the script);
- `cd` has exactly one argument, an existing directory written as `/x`, `./x`, `../x`, `~` or `~/x` (`~` is `$HOME`). Not accepted: a bare relative path such as `cd sub` (`CDPATH` could send it elsewhere), options, `cd -`, `~user`, and a `..` that crosses a symlink (shells can resolve that two ways);
- no `GIT_DIR`, `GIT_WORK_TREE`, `--git-dir` or `--work-tree` anywhere, and `-C` only as `git -C <plain path> ...`.

A shell can read such a command in only one way, and a command in a `&&` chain runs only if every `cd` before it succeeded. So each `git ...` command is checked against the directory of the last `cd` before it (`git -C <path>` still wins for its own command, resolved against that directory).

The tracked directory replaces the session directory only while every command in the chain so far is `cd` or `git`. Any other command could be a shell function or alias that changes directory (`z`, `take`), which the hook cannot see. Once one has appeared, a git command after a `cd` must pass against both the tracked directory and the session directory:

| Command | Session on | Result |
|---|---|---|
| `cd <feature-worktree> && git rebase origin/main` | `main` | allowed |
| `cd <main-checkout> && git rebase origin/main` | a feature branch | blocked |
| `cd <feature-worktree> && git -C <main-checkout> rebase` | any | blocked |
| `cd <dir outside any repo> && git rebase` | any | allowed (git fails there) |
| `git commit -m "fix cd handling" && git push` | a feature branch | allowed (no `cd` command, only the word) |
| `cd <feature-worktree> && git add . && git commit -m "x" && git push` | `main` | allowed (only `cd` and `git`) |
| `cd <feature-worktree> && make test && git push` | `main` | blocked (`make` is neither, so the session counts too) |
| `cd <feature-worktree> && make test && git push` | another feature branch | allowed |
| `cd <main-checkout> && make test && git push` | a feature branch | blocked |

After a `cd`, a command in the chain that is not `git ...` itself but mentions a git operation (`nice git rebase`, `python3 -c "..."`) is checked with an unknown directory, because something else decides where that operation runs.

*Tier B: everything else.* The command is checked against the session directory by the same procedure the hook used before it followed `cd` (`check_parts`). On top of that, the directory is treated as unknown when the raw command text contains the word `cd`, `chdir`, `pushd` or `popd`, or `GIT_DIR`, `GIT_WORK_TREE`, `--git-dir` or `--work-tree`. With an unknown directory every branch-dependent check blocks, and the message says to run the git command on its own with `git -C <path>` or in a plain `cd /path && git ...` chain. Commands that name their target (`git push origin feature-x`) and commands without such a git operation are unaffected.

**Invariant:** the hook blocks everything it blocked before it followed `cd`, with one exception: a plain chain made of nothing but `cd` and `git` commands, where it knows the directory each git command runs in. This holds by construction, not through the list of excluded first words:

- Tier B runs the old procedure unchanged and can only add blocks.
- A plain chain that contains any other command still checks every git command against the session directory, as the old procedure did.

`test_no_push_main.py` checks the invariant against a frozen copy of the old hook (`testdata/no-push-main.before-T-2625.py`). An error in the new logic gives the Tier B "unknown directory" result.

**Accepted false positives:** Tier B does not parse the command, so it blocks branch-dependent git commands on a feature branch when the directory only looks uncertain:

- `cd <feature-worktree>; git rebase`, `cd $DIR && git push`, `cd sub && git push`, `(cd x && make) && git push`, a `cd` chain with a redirect, pipe or `$(...)`
- a commit message in a heredoc or `$(...)` that contains the word `cd`, followed by a bare `git push` in the same command
- `echo 'run cd x'; git push`, or a file named `ci-cd.yml` in such a command: the word match is on the raw text
- `cd <main-checkout>; git -C <feature-worktree> rebase`: `-C` does not rescue an unknown directory

Run the git command on its own, use `git -C <path>`, or write a plain chain.

This is deliberate. Do not add shell parsing to Tier B to avoid these: an earlier version of this change scanned quotes, heredocs and substitutions by hand, and it allowed protected-branch operations wherever the scanner and the real shell disagreed.

**Not covered:**

- A shell function or alias named `cd` or `git` itself. A chain of only `cd` and `git` commands is trusted to run the real ones.
- What git itself runs: git aliases, `rebase --exec`, git hooks.
- From a feature-branch session, a function or alias that changes directory into a protected checkout (`cd <feature2> && z main && git rebase`). The hook did not catch this before either; the session check only guarantees that nothing it used to block gets through.

**Gaps that predate this change:**

The old checks have limits that have nothing to do with `cd`. Tier B is those checks, so it has the same limits. They are left alone here because the invariant depends on the old procedure staying as it was; they need their own ticket.

- No split on `&`, `|` or newlines: `git push origin HEAD:main & git status`, `true | git push`, and a `git push` on the second line of a command are not detected.
- Trailing text after an explicit push: `git push origin main 2>&1`, `git push origin main | tail`, `git push origin main # comment`.
- `-C` forms the hook does not read: `git -C ~/x rebase`, `git -C "<path>" rebase`, and `git commit --amend -C HEAD` (the `HEAD` is taken for a directory).
- `bash -c 'git rebase x'`: `-c 'git` is stripped as a git option.

## Adding New Hooks

1. Add the hook script to this directory
2. Make it executable: `chmod +x your-hook.py`
3. Register it in `.claude/settings.json` with the appropriate event (`PreToolUse`, `PostToolUse`, etc.)
4. Document it in this README
