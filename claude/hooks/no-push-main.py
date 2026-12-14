#!/usr/bin/env python3
"""Pre-tool-use hook that protects main/master branches.

Blocks:
- git push: direct, force, bare (when on protected branch), refspec targets
  including `+main` (force via refspec), `HEAD:refs/heads/main`, and `HEAD`
  while on a protected branch, plus `--mirror` / `--all`
- git history rewriting: reset --hard, rebase, commit --amend
- git destructive operations: checkout ., restore ., clean -f
- git branch manipulation: branch -D/-f, push --delete, push origin :main
- cwd-dependent checks use the directory of a preceding `cd`; if it cannot be
  resolved statically they assume a protected branch (see README)
- gh CLI: API calls that modify refs/branches/protection, repo deletion,
  admin merges, force syncs, and mutating gh api calls targeting protected branches
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

PROTECTED = {"main", "master"}

# Stand-in for a working directory we cannot determine statically (see
# _resolve_cd). get_current_branch reports it as a protected branch, so every
# cwd-dependent check (bare push, rebase, reset --hard, commit --amend, ...)
# blocks. Commands that name their target explicitly are unaffected.
UNKNOWN_DIR = "<unresolved directory>"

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


def get_current_branch(cwd: str | None = None):
    if cwd == UNKNOWN_DIR:
        return sorted(PROTECTED)[0]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=cwd,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except Exception:
        return None


def on_protected_branch(cwd: str | None = None):
    """Return the branch name if on a protected branch, else None."""
    current = get_current_branch(cwd)
    return current if current in PROTECTED else None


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

    if target_branch in PROTECTED:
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


def _split_compound_command(command: str) -> list[tuple[str, str]]:
    """Split a compound shell command into (operator, part) pairs.

    The operator is the separator (&&, ||, ;, &, newline) that precedes the
    part; it is "" for the first part. Uses a simple split that handles the
    common case of chained commands. Does not attempt to parse full shell
    syntax (quotes, subshells, pipes, etc.) since those are rare in the
    tool-use context; see _CD_WORD for how directory changes cope with that.
    """
    tokens = re.split(r"\s*(&&|\|\||;|&|\n)\s*", command)
    result = []
    for i in range(0, len(tokens), 2):
        if tokens[i].strip():
            result.append((tokens[i - 1] if i else "", tokens[i].strip()))
    return result


# A directory-changing command anywhere in a part, including inside a
# subshell, group or pipeline.
_CD_WORD = re.compile(r"(?:^|[\s(){};&|`])(?:cd|pushd|popd)(?=$|[\s(){};&|`])")
# Shell syntax that means a `cd` part is not a plain, standalone `cd <path>`.
_NOT_PLAIN_CD = re.compile(r"[|(){}<>$`*?\[]")


def _resolve_cd(part: str, base: str | None) -> str | None:
    """Return the directory a plain `cd` part moves to, or None if unknown.

    `base` is the directory before the cd (None means the session cwd).
    Handled: absolute and relative paths, `~`, bare `cd` (HOME), `--`/-L/-P.
    Unknown (None): variables, command substitution, globs, quotes that fail
    to parse, `cd -`, other options, extra arguments, pushd/popd, and any cd
    combined with pipes, redirects, groups or subshells.
    """
    if _NOT_PLAIN_CD.search(part):
        return None
    try:
        words = shlex.split(part)
    except ValueError:
        return None
    if words[0] != "cd":
        return None
    args = [w for w in words[1:] if w not in ("--", "-L", "-P")]
    if len(args) > 1 or (args and args[0].startswith("-")):
        return None
    arg = os.path.expanduser(args[0] if args else "~")
    if arg.startswith("~") or (base == UNKNOWN_DIR and not os.path.isabs(arg)):
        return None
    return os.path.realpath(os.path.join(base or os.getcwd(), arg))


def _update_dirs(dirs: set, op: str, next_op: str, part: str) -> set:
    """Return the set of directories the next command may run in.

    `dirs` holds every directory the previous parts may have left us in
    (None is the session cwd). The set has more than one entry when a cd may
    not have run, so callers check each one and block if any is protected.
    """
    if not _CD_WORD.search(part):
        return dirs
    new = set()
    for base in dirs:
        target = _resolve_cd(part, base)
        if target is None:
            # Not statically resolvable: assume the worst. UNKNOWN_DIR alone
            # covers every other directory because it is always "protected".
            return {UNKNOWN_DIR}
        # A cd to a missing directory fails and leaves us where we were.
        new.add(target if os.path.isdir(target) else base)
    # `cd X || cmd` runs cmd only if the cd failed; `cmd || cd X` may skip the
    # cd. Either way the old directory stays possible.
    return dirs | new if "||" in (op, next_op) else new


def _git_dirs(cmd: str, dirs: set) -> list:
    """Directories to run branch detection in for one git command."""
    c = extract_git_cwd(cmd)  # `-C` on the git command beats the cd
    result = []
    for d in dirs:
        if c is None:
            cwd = d
        elif os.path.isabs(c) or d is None:
            cwd = c
        else:
            cwd = UNKNOWN_DIR if d == UNKNOWN_DIR else os.path.join(d, c)
        if cwd not in result:
            result.append(cwd)
    return result


def check_command(command: str) -> str | None:
    """Return a reason string if the command should be blocked, None otherwise."""
    git_checks = [check_push, check_history_rewrite, check_destructive, check_branch_manipulation]
    gh_checks = [check_gh_commands]

    parts = _split_compound_command(command)
    dirs: set = {None}  # None is the session cwd
    for i, (op, part) in enumerate(parts):
        cmd = " ".join(part.split())
        next_op = parts[i + 1][0] if i + 1 < len(parts) else ""
        dirs = _update_dirs(dirs, op, next_op, cmd)

        if re.search(r"\bgit\b", cmd):
            # Normalize away global git options like -C, --git-dir, -c so that
            # `git -C /some/path push` is checked the same as `git push`.
            normalized = strip_git_global_opts(cmd)
            for cwd in _git_dirs(cmd, dirs):
                for check in git_checks:
                    if check is check_branch_manipulation:
                        reason = check(normalized)
                    else:
                        reason = check(normalized, cwd)
                    if reason:
                        if cwd == UNKNOWN_DIR:
                            reason += (
                                " (the working directory is unknown after a cd/pushd/"
                                "popd/subshell; use `git -C <path>` or a plain `cd <path>`)"
                            )
                        return reason

        if re.search(r"\bgh\b", cmd):
            for check in gh_checks:
                reason = check(cmd)
                if reason:
                    return reason

    return None


def main():
    data = json.load(sys.stdin)
    command = data.get("tool_input", {}).get("command", "")

    reason = check_command(command)
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
