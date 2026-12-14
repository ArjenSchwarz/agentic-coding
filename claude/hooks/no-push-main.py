#!/usr/bin/env python3
"""Pre-tool-use hook that protects main/master branches.

Blocks:
- git push: direct, force, bare (when on protected branch), refspec targets
  including `+main` (force via refspec), `HEAD:refs/heads/main`, and `HEAD`
  while on a protected branch, plus `--mirror` / `--all`
- git history rewriting: reset --hard, rebase, commit --amend
- git destructive operations: checkout ., restore ., clean -f
- git branch manipulation: branch -D/-f, push --delete, push origin :main
- gh CLI: API calls that modify refs/branches/protection, repo deletion,
  admin merges, force syncs, and mutating gh api calls targeting protected branches

Which directory a git command runs in (T-2625), see README.md:
- Tier A, a plain chain (simple commands joined only by `&&`, nothing for the
  shell to expand): every `cd` is followed exactly, and each git command is
  checked against the directory it runs in. A command can pass where the
  session directory would block only if the chain so far is nothing but `cd`
  and git commands that cannot switch branches.
- Tier B, everything else: the checks run against the session directory, as
  they did before the hook followed `cd`. If the command also mentions a
  directory change, the directory is unknown and every check that depends on
  the current branch blocks.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

PROTECTED = {"main", "master"}

# Stands in for the directory of a git command when the hook cannot tell where
# it runs, or which branch will be checked out there by then. Branch detection
# then reports UNKNOWN_BRANCH, which counts as protected.
UNKNOWN_DIR = "<unknown directory>"
UNKNOWN_BRANCH = "what may be a protected branch"
UNKNOWN_HINT = (
    " The hook could not tell which directory or branch this git command runs"
    " on. Run the git command on its own as `git -C <path> ...`. A plain"
    " `cd /abs/path && git ...` chain (only `cd` and `git` commands joined by"
    " `&&`) is also followed, until a git command in it can switch branches"
    " (`checkout`, `switch`, a rebase with options or two arguments)."
)


def is_protected(branch: str | None) -> bool:
    return branch in PROTECTED or branch == UNKNOWN_BRANCH


# Regex matching git global options that take an argument (flag + value).
# These appear between `git` and the subcommand and must be stripped
# so that patterns like `\bgit\s+push\b` still match.
_GIT_GLOBAL_OPT_WITH_ARG = re.compile(
    r"(?:^|\s)(?:-C|-c|--git-dir|--work-tree|--namespace|--super-prefix"
    r"|--config-env|--literal-pathspecs|--glob-pathspecs"
    r"|--noglob-pathspecs|--icase-pathspecs)\s+\S+"
)

# Regex matching git global flags that are standalone (no argument).
_GIT_GLOBAL_FLAG = re.compile(
    r"(?:^|\s)(?:--bare|--no-replace-objects|--no-lazy-fetch"
    r"|--no-optional-locks|--no-pager|--paginate|-p|--html-path"
    r"|--man-path|--info-path|--version)(?=\s|$)"
)


def strip_git_global_opts(cmd: str) -> str:
    """Remove git global options so `git -C /path push` becomes `git push`."""
    result = _GIT_GLOBAL_OPT_WITH_ARG.sub("", cmd)
    result = _GIT_GLOBAL_FLAG.sub("", result)
    return " ".join(result.split())


def extract_git_cwd(cmd: str) -> str | None:
    """Extract the working directory for a git command from `-C <path>`.

    Returns the last `-C` path if present (git applies multiple `-C` flags
    sequentially; the last one is the effective cwd for branch detection),
    else None. `--git-dir` / `--work-tree` are not handled here — they
    redirect the gitdir/worktree without changing the shell cwd and require
    different semantics; rebase/push in worktrees normally use `-C`.
    """
    matches = re.findall(r"(?:^|\s)-C\s+(\S+)", cmd)
    return matches[-1] if matches else None


def _git_output(args: list[str], cwd: str | None) -> str | None:
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=5, cwd=cwd)
        return result.stdout.strip() if result.returncode == 0 else None
    except Exception:
        return None


def get_current_branch(cwd: str | None = None):
    if cwd == UNKNOWN_DIR:
        return UNKNOWN_BRANCH
    # The answer from before T-2625. It stands whenever it is a protected
    # branch, so nothing that counted as protected stops counting.
    abbrev = _git_output(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    if abbrev in PROTECTED:
        return abbrev
    # --abbrev-ref prints `heads/main` when a tag named `main` exists, and
    # fails on a branch without commits. The symbolic ref is exact for both.
    ref = _git_output(["symbolic-ref", "-q", "HEAD"], cwd)
    if ref and ref.startswith("refs/heads/"):
        return ref[len("refs/heads/"):]
    return abbrev


def on_protected_branch(cwd: str | None = None):
    """Return the branch name if on a protected branch, else None."""
    current = get_current_branch(cwd)
    return current if is_protected(current) else None


def resolve_push_target(refspec: str, cwd: str | None = None) -> str | None:
    """Resolve a push refspec to its destination branch name.

    Strips a leading `+` (force marker), takes the part after the last `:`
    (the destination side of `src:dst`), strips a `refs/heads/` prefix, and
    resolves a literal `HEAD` to the current branch. So `+main`,
    `HEAD:refs/heads/main`, and (while on main) `HEAD` all resolve to `main`.
    """
    spec = refspec.lstrip("+")
    dest = spec.split(":")[-1] if ":" in spec else spec
    dest = re.sub(r"^refs/heads/", "", dest)
    if dest == "HEAD":
        return get_current_branch(cwd)
    return dest


def check_push(cmd: str, cwd: str | None = None) -> str | None:
    """Check git push commands."""
    if not re.search(r"\bgit\s+push\b", cmd):
        return None

    # --mirror / --all push every local ref (including protected branches) to
    # the remote, so they can update main without ever naming it.
    if re.search(r"(?:^|\s)--mirror(?:\s|$)", cmd):
        return "git push --mirror is not allowed. It rewrites every remote ref, including protected branches."
    if re.search(r"(?:^|\s)--all(?:\s|$)", cmd):
        return "git push --all is not allowed. It pushes every local branch, including protected ones."

    # Force is signalled by an explicit flag OR a leading `+` on a refspec
    # (e.g. `git push origin +main`).
    is_force = bool(re.search(r"(?:^|\s)(-f|--force|--force-with-lease)(?:\s|$)", cmd)) or bool(
        re.search(r"(?:^|\s)\+\S", cmd)
    )

    # git push --delete origin main / git push origin :main
    for branch in PROTECTED:
        if re.search(rf"(?:^|\s)--delete\s+\S+\s+{branch}\b", cmd):
            return f"Deleting remote {branch} is not allowed."
        if re.search(rf"\bgit\s+push\s+\S+\s+:{branch}\b", cmd):
            return f"Deleting remote {branch} is not allowed."

    # Strip flags to get: git push [remote] [refspec...]
    stripped = re.sub(r"\s+(-u|--set-upstream|-f|--force|--force-with-lease|--no-verify|--tags|--dry-run|--delete)(?=\s|$)", "", cmd)
    stripped = " ".join(stripped.split())

    match = re.match(r"^git push(?:\s+(\S+))?(?:\s+(\S+))?\s*$", stripped)
    if not match:
        return None

    refspec = match.group(2)

    target_branch = resolve_push_target(refspec, cwd) if refspec else None

    if is_protected(target_branch):
        if is_force:
            return f"Force push to {target_branch} is not allowed."
        return f"Pushing to {target_branch} is not allowed. Use a feature branch and a PR."

    if target_branch is None:
        branch = on_protected_branch(cwd)
        if branch:
            if is_force:
                return f"Force push while on {branch} is not allowed."
            return f"Pushing while on {branch} is not allowed. Use a feature branch and a PR."

    return None


def check_history_rewrite(cmd: str, cwd: str | None = None) -> str | None:
    """Check commands that rewrite history: reset --hard, rebase, commit --amend."""
    # git reset --hard (while on protected branch)
    if re.search(r"\bgit\s+reset\b", cmd) and re.search(r"(?:^|\s)--hard(?:\s|$)", cmd):
        branch = on_protected_branch(cwd)
        if branch:
            return f"git reset --hard while on {branch} is not allowed."

    # git rebase (while on protected branch)
    if re.search(r"\bgit\s+rebase\b", cmd):
        branch = on_protected_branch(cwd)
        if branch:
            return f"git rebase while on {branch} is not allowed."

    # git commit --amend (while on protected branch)
    if re.search(r"\bgit\s+commit\b", cmd) and re.search(r"(?:^|\s)--amend(?:\s|$)", cmd):
        branch = on_protected_branch(cwd)
        if branch:
            return f"git commit --amend while on {branch} is not allowed."

    return None


def check_destructive(cmd: str, cwd: str | None = None) -> str | None:
    """Check destructive working tree operations: checkout ., restore ., clean -f."""
    # git checkout . or git checkout -- .
    if re.search(r"\bgit\s+checkout\s+(--\s+)?\.\s*$", cmd):
        branch = on_protected_branch(cwd)
        if branch:
            return f"git checkout . while on {branch} is not allowed. Uncommitted work may be lost."

    # git restore . or git restore --staged .
    if re.search(r"\bgit\s+restore\b", cmd) and re.search(r"\.\s*$", cmd):
        branch = on_protected_branch(cwd)
        if branch:
            return f"git restore . while on {branch} is not allowed. Uncommitted work may be lost."

    # git clean -f
    if re.search(r"\bgit\s+clean\b", cmd) and re.search(r"(?:^|\s)-[a-zA-Z]*f", cmd):
        branch = on_protected_branch(cwd)
        if branch:
            return f"git clean -f while on {branch} is not allowed. Untracked files may be lost."

    return None


def check_branch_manipulation(cmd: str) -> str | None:
    """Check branch deletion/force-move: branch -D main, branch -f main."""
    if not re.search(r"\bgit\s+branch\b", cmd):
        return None

    for branch in PROTECTED:
        # git branch -D main / git branch --delete --force main
        if re.search(r"(?:^|\s)(-D|--delete)(?:\s|$)", cmd) and re.search(rf"\b{branch}\b", cmd):
            return f"Deleting branch {branch} is not allowed."

        # git branch -f main <ref> / git branch --force main <ref>
        if re.search(r"(?:^|\s)(-f|--force)(?:\s|$)", cmd) and re.search(rf"\b{branch}\b", cmd):
            return f"Force-moving branch {branch} is not allowed."

    return None


def check_gh_api(cmd: str) -> str | None:
    """Check gh api calls that could modify protected branches or repo settings."""
    if not re.search(r"\bgh\s+api\b", cmd):
        return None

    is_mutating = bool(re.search(r"(?:^|\s)-X\s+(DELETE|PATCH|PUT|POST)\b", cmd))

    # gh api without -X defaults to GET for reads, but POST for graphql
    if not is_mutating:
        # Check for graphql mutations
        if re.search(r"\bgraphql\b", cmd) and re.search(r"mutation\s*\{|mutation\b", cmd):
            is_mutating = True
        # Check for --input (sends data, implies POST)
        if re.search(r"(?:^|\s)--input(?:\s|$)", cmd):
            is_mutating = True
        # Check for -f/-F (field flags imply POST when no -X is set)
        if re.search(r"(?:^|\s)-[fF]\s+", cmd) and not re.search(r"(?:^|\s)-X\s+GET\b", cmd):
            is_mutating = True

    if not is_mutating:
        return None

    # Block mutating API calls that target protected branch refs
    for branch in PROTECTED:
        if re.search(rf"refs/heads/{branch}\b", cmd):
            return f"Mutating gh api call targeting refs/heads/{branch} is not allowed."
        if re.search(rf"branches/{branch}/protection", cmd):
            return f"gh api call modifying {branch} branch protection is not allowed."

    # Block deletion of rulesets
    if re.search(r"rulesets/\d+", cmd) and re.search(r"(?:^|\s)-X\s+DELETE\b", cmd):
        return "Deleting repository rulesets via gh api is not allowed."

    return None


def check_gh_commands(cmd: str) -> str | None:
    """Check gh subcommands that could damage protected branches."""
    if not re.search(r"\bgh\b", cmd):
        return None

    # gh repo delete
    if re.search(r"\bgh\s+repo\s+delete\b", cmd):
        return "gh repo delete is not allowed."

    # gh repo sync --force --branch main
    if re.search(r"\bgh\s+repo\s+sync\b", cmd):
        is_force = bool(re.search(r"(?:^|\s)--force(?:\s|$)", cmd))
        for branch in PROTECTED:
            if re.search(rf"(?:^|\s)--branch\s+{branch}\b", cmd):
                if is_force:
                    return f"gh repo sync --force --branch {branch} is not allowed."

    # gh repo edit --default-branch (changing default branch)
    if re.search(r"\bgh\s+repo\s+edit\b", cmd) and re.search(r"(?:^|\s)--default-branch(?:\s|$)", cmd):
        return "Changing the default branch via gh repo edit is not allowed."

    # gh pr merge --admin (bypassing required checks)
    if re.search(r"\bgh\s+pr\s+merge\b", cmd) and re.search(r"(?:^|\s)--admin(?:\s|$)", cmd):
        return "gh pr merge --admin is not allowed. Merge without bypassing required checks."

    # gh api (delegate to detailed check)
    reason = check_gh_api(cmd)
    if reason:
        return reason

    return None


def _split_compound_command(command: str) -> list[str]:
    """Split a compound shell command on &&, ||, and ; into individual commands.

    Uses a simple split that handles the common case of chained commands.
    Does not attempt to parse full shell syntax (subshells, pipes, etc.)
    since those are rare in the tool-use context.
    """
    # Split on && || ; but not inside quoted strings.
    # For robustness, split on the operators and strip each part.
    parts = re.split(r"\s*(?:&&|\|\||;)\s*", command)
    return [p.strip() for p in parts if p.strip()]


def git_directory(cmd: str, directory: str | None) -> str | None:
    """Where the git command in `cmd` runs when the shell is in `directory`.

    `directory` is None for the session directory, which leaves the `-C` path
    (or None) exactly as the hook used it before T-2625.
    """
    path = extract_git_cwd(cmd)
    if path is None or directory == UNKNOWN_DIR:
        return directory
    return os.path.join(directory, path) if directory else path


def check_parts(command: str, directory: str | None = None) -> str | None:
    """Split `command` on && || ; and run every check on each part.

    This is the whole decision procedure from before T-2625. Called with
    directory=None it is that procedure unchanged; keep it that way.
    """
    git_checks = [check_push, check_history_rewrite, check_destructive, check_branch_manipulation]
    gh_checks = [check_gh_commands]

    for part in _split_compound_command(command):
        cmd = " ".join(part.split())

        if re.search(r"\bgit\b", cmd):
            # `-C <path>` wins over the shell's directory, so branch detection
            # runs in the worktree the git command actually operates on.
            cwd = git_directory(cmd, directory)
            # Normalize away global git options like -C, --git-dir, -c so that
            # `git -C /some/path push` is checked the same as `git push`.
            normalized = strip_git_global_opts(cmd)
            for check in git_checks:
                if check is check_branch_manipulation:
                    reason = check(normalized)
                else:
                    reason = check(normalized, cwd)
                if reason:
                    return reason + (UNKNOWN_HINT if UNKNOWN_BRANCH in reason else "")

        if re.search(r"\bgh\b", cmd):
            for check in gh_checks:
                reason = check(cmd)
                if reason:
                    return reason

    return None


# --- Tier A: a plain chain ---------------------------------------------------

# A word is bare safe characters, a single-quoted string, or a double-quoted
# string without anything the shell expands. Quoted strings may span lines.
_WORD = r"""[A-Za-z0-9_./:@%+,=~-]+|'[^']*'|"[^"\\$`]*\""""
_SIMPLE = rf"(?:{_WORD})(?:[ \t]+(?:{_WORD}))*"
_PLAIN_CHAIN = re.compile(rf"[ \t]*{_SIMPLE}[ \t]*(?:&&[ \t]*{_SIMPLE}[ \t]*)*")
_TOKEN = re.compile(rf"&&|{_WORD}")

# A path with nothing in it for the shell to expand (so no `~` and no `=`).
_LITERAL_PATH = re.compile(r"[A-Za-z0-9_./:@%+,-]+")

# The one `-C` form trusted in a plain chain: `git -C <literal path> ...` with
# no other `-C` anywhere. extract_git_cwd reads it the way git does.
_GIT_C = re.compile(rf"git -C {_LITERAL_PATH.pattern}(?: (?:(?!-C).)*)?", re.DOTALL)

# First words that can change the shell's directory or state without being a
# plain `cd`, or that run another command line. A chain using one is not plain.
# This is defence in depth: the list cannot know the user's own functions and
# aliases, which is why plain_chain keeps the session directory in play once
# a chain contains anything but `cd` and `git`.
_NOT_PLAIN = frozenset(
    "builtin command eval exec source . - time noglob nocorrect repeat coproc "
    "pushd popd chdir export declare typeset local readonly unset set setopt "
    "unsetopt shopt alias unalias hash enable disable trap read "
    "env sudo bash sh zsh".split()
)

# Git subcommands that leave HEAD on the branch it is on, whatever their
# options. Anything else (checkout, switch, branch, worktree, symbolic-ref,
# reset, an alias, ...) is treated as able to switch branches.
_KEEPS_BRANCH = frozenset("add commit status diff log show fetch pull merge push".split())

# Text that means the hook cannot know where a git command runs (Tier B).
_GIT_DIR_OVERRIDE = re.compile(r"GIT_DIR|GIT_WORK_TREE|--git-dir|--work-tree")
_DIR_CHANGE_WORD = re.compile(r"\b(?:cd|chdir|pushd|popd)\b")


def cd_target(cwd: str | None, args: list[str]) -> str | None:
    """Return the directory `cd <args>` certainly ends up in, or None.

    Accepted: exactly one argument, naming an existing directory, written as
    `/x`, `./x`, `../x`, `~` or `~/x`. A bare `sub` is not accepted (CDPATH
    could send it elsewhere), nor are options, `-` or `~user`. `cwd` is the
    directory the chain is in, None for the session directory.
    """
    if len(args) != 1:
        return None
    arg = args[0]
    if arg[0] in "'\"":
        path = arg[1:-1]
    elif _LITERAL_PATH.fullmatch(arg):
        path = arg
    elif arg == "~" or (arg.startswith("~/") and _LITERAL_PATH.fullmatch(arg[1:])):
        path = os.environ["HOME"] + arg[1:]  # no HOME: KeyError, so unknown
    else:
        return None
    if not (path in (".", "..") or path.startswith(("/", "./", "../"))):
        return None
    if not path.startswith("/"):
        if cwd is None:
            cwd = os.getcwd()
            # A shell keeps an inherited $PWD that reaches the session
            # directory through a symlink, and `cd ..` then depends on it.
            pwd = os.environ.get("PWD", cwd)
            if pwd != cwd and os.path.realpath(pwd) == os.path.realpath(cwd):
                return None
        path = os.path.join(cwd, path)
    # `..` must mean the same whether the shell resolves it by name (the
    # default) or through symlinks (`set -P`, zsh `chase_links`).
    logical = os.path.normpath(path)
    if not os.path.isdir(logical) or os.path.realpath(logical) != os.path.realpath(path):
        return None
    return logical


def keeps_branch(args: list[str]) -> bool:
    """True if `git <args>` certainly leaves HEAD on the branch it is on.

    `args` starts at the subcommand, so an option before it is not on the list.
    """
    if args[:1] == ["rebase"]:
        # Only `git rebase [<upstream>]`: `git rebase <upstream> <branch>`
        # switches to <branch>, and --continue / --abort finish a rebase that
        # may have started that way.
        return len(args) <= 2 and all(word[0] not in "-'\"" for word in args[1:])
    if args[:1] == ["stash"]:
        # `git stash branch <name>` creates and checks out a branch.
        return not any(word.strip("'\"") == "branch" for word in args)
    return bool(args) and args[0] in _KEEPS_BRANCH


def plain_chain(command: str) -> list[tuple[str, str | None, bool]] | None:
    """Tier A: return [(simple command, directory, session too)], or None.

    None means the command is not a plain chain. Until the first `cd`, the
    directory is None: the session directory, as before T-2625. After a `cd`,
    a step is one of:

    - (git command, path of the last `cd`, False): exact. Only when every
      command so far is `cd` or a git command that cannot switch branches, so
      the branch the hook reads in that directory is the one git will be on.
    - (git command, path, True): some other command ran before it, and it
      might be a function or alias that changes directory. The command has to
      pass in the tracked directory and in the session directory.
    - (git command, UNKNOWN_DIR, False): an earlier git command may have
      switched branches, or this one is a rebase that may act on another branch.
    - (other command, UNKNOWN_DIR, False): if its text mentions a git
      operation, something else decides where that runs.
    """
    if not _PLAIN_CHAIN.fullmatch(command) or _GIT_DIR_OVERRIDE.search(command):
        return None
    steps, words, cwd = [], [], None
    only_cd_and_git = branch_kept = True
    for token in _TOKEN.findall(command) + ["&&"]:
        if token != "&&":
            words.append(token)
            continue
        name, text = words[0], " ".join(words)
        if "=" in name or name[0] in "'\"" or name in _NOT_PLAIN:
            return None
        if name == "cd":
            cwd = cd_target(cwd, words[1:])
            if cwd is None:
                return None
        elif name != "git":
            only_cd_and_git = False
            steps.append((text, cwd and UNKNOWN_DIR, False))
        elif "-C" in text and not _GIT_C.fullmatch(text):
            return None
        else:
            args = words[3:] if words[1:2] == ["-C"] else words[1:]
            keeps = keeps_branch(args)
            if cwd and (not branch_kept or (args[:1] == ["rebase"] and not keeps)):
                steps.append((text, UNKNOWN_DIR, False))
            else:
                steps.append((text, cwd, bool(cwd) and not only_cd_and_git))
            branch_kept = branch_kept and keeps
        words = []
    return steps


def check_steps(steps: list[tuple[str, str | None, bool]]) -> str | None:
    """Check the steps of a plain chain (Tier A), each in its own directory."""
    for text, directory, session_too in steps:
        reason = check_parts(text, directory)
        if not reason and session_too:
            # A block from the session directory, which may not be where this
            # runs, is worded for an unknown directory.
            session = check_parts(text)
            reason = session and (check_parts(text, UNKNOWN_DIR) or session)
        if reason:
            return reason
    return None


def check_command(command: str) -> str | None:
    """Return a reason string if the command should be blocked, None otherwise."""
    unknown = bool(_DIR_CHANGE_WORD.search(command) or _GIT_DIR_OVERRIDE.search(command))
    try:
        steps = plain_chain(command)
        if steps is not None:
            return check_steps(steps)
    except Exception:
        # A bug or an odd path (e.g. a NUL byte) must not allow. Tier B with
        # an unknown directory blocks whatever a plain chain could block.
        unknown = True

    # Tier B. check_parts(command) is the hook from before T-2625, so nothing
    # it blocked can get through. With an unknown directory the second call
    # can only add blocks, and its wording does not claim to know the branch.
    old = check_parts(command)
    return (check_parts(command, UNKNOWN_DIR) or old) if unknown else old


def main():
    data = json.load(sys.stdin)
    command = data.get("tool_input", {}).get("command", "")

    reason = check_command(command)
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
