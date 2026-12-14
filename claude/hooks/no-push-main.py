#!/usr/bin/env python3
"""Pre-tool-use hook that protects main/master branches.

Blocks:
- git push: direct, force, bare (when on protected branch), refspec targets
  including `+main` (force via refspec), `HEAD:refs/heads/main`, and `HEAD`
  while on a protected branch, plus `--mirror` / `--all`
- git history rewriting: reset --hard, rebase, commit --amend
- git destructive operations: checkout ., restore ., clean -f
- git branch manipulation: branch -D/-f, push --delete, push origin :main
- cwd-dependent checks use the directory of a preceding `cd`. If the cd may
  not have run, the previous directory is checked too; if the directory
  cannot be resolved statically they assume a protected branch (see README)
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


class _Unparsed(Exception):
    """The command uses shell syntax the scanner cannot follow."""


# `<<[-] DELIM` with the delimiter bare, backslash-escaped or quoted.
_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([\w.+-]+))")


def _skip_heredocs(command: str, pos: int, heredocs: list) -> int:
    """Return the index just past the bodies of `heredocs`, which start at pos."""
    for delimiter, strip_tabs in heredocs:
        while True:
            if pos >= len(command):
                raise _Unparsed("unterminated heredoc")
            end = command.find("\n", pos)
            end = len(command) if end < 0 else end
            line = command[pos:end]
            pos = min(end + 1, len(command))
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
    return pos


def _scan(command: str) -> list[tuple[str, str, str]]:
    """Split a shell command into (operator, raw, code) parts.

    Parts are separated by an unquoted `&&`, `||`, `;`, `&` or newline that is
    not inside a `$(...)`, backtick or `${...}` substitution. `operator` is the
    separator before the part ("" for the first). `raw` is the part's text
    with comments and backslash-newline continuations removed. `code` is `raw`
    without the text that the shell does not run: the contents of quoted
    strings, and heredoc bodies. Substitutions stay in `code`, also inside
    double quotes and unquoted heredocs, because the shell runs them.

    So a multi-line commit message or heredoc body is never split into
    "commands", and a `cd` word in one is not in `code`. Plain `( ... )` and
    `{ ... }` are not tracked: their contents are split like top-level
    commands, and _DirTracker stops following `cd` once it sees them.

    Raises _Unparsed on unbalanced quotes, substitutions or heredocs.
    """
    parts: list[tuple[str, str, str]] = []
    op = ""
    raw: list[str] = []
    code: list[str] = []
    stack: list[str] = []  # closers of the open contexts: " ` ) }
    heredocs: list[tuple[str, bool]] = []  # (delimiter, strip_tabs) awaiting a body
    live_heredoc = False  # an awaited body has no quoted delimiter
    i, n = 0, len(command)

    def emit(text: str, is_code: bool = True) -> None:
        raw.append(text)
        if is_code:
            code.append(text)

    def split(next_op: str) -> None:
        nonlocal op, raw, code
        text = "".join(raw).strip()
        if text:
            parts.append((op, text, "".join(code).strip()))
            op = next_op
        # An empty part (`a &&\n b`, `a &\n b`) keeps the earlier operator.
        raw, code = [], []

    while i < n:
        ch, two = command[i], command[i : i + 2]
        ctx = stack[-1] if stack else ""

        if ch == "\\":
            if two != "\\\n":  # backslash-newline joins two lines
                emit(two, ctx != '"')
            i += 2
        elif ctx == '"':
            if ch == '"':
                stack.pop()
                emit(ch)
            elif two in ("$(", "${"):
                stack.append(")" if two == "$(" else "}")
                emit(two)
                i += 1
            elif ch == "`":
                stack.append(ch)
                emit(ch)
            else:
                emit(ch, False)
            i += 1
        elif ch == "'":
            ansi_c = i > 0 and command[i - 1] == "$"  # $'...' allows \'
            end = i + 1
            while end < n and command[end] != "'":
                end += 2 if ansi_c and command[end] == "\\" else 1
            if end >= n:
                raise _Unparsed("unterminated single quote")
            raw.append(command[i : end + 1])
            code.append("''")
            i = end + 1
        elif ch == '"':
            stack.append(ch)
            emit(ch)
            i += 1
        elif ch == "`":
            if ctx == "`":
                stack.pop()
            else:
                stack.append(ch)
            emit(ch)
            i += 1
        elif two in ("$(", "${"):
            stack.append(")" if two == "$(" else "}")
            emit(two)
            i += 2
        elif ch == "(" and ctx == ")":  # nested parens inside $( ... )
            stack.append(")")
            emit(ch)
            i += 1
        elif ch == ctx and ch in ")}":
            stack.pop()
            emit(ch)
            i += 1
        elif ch == "#" and ctx != "}" and (i == 0 or command[i - 1] in " \t\n;&|()<>"):
            end = command.find("\n", i)  # comment: skip to the end of the line
            i = n if end < 0 else end
        elif two == "<<" and ctx != "}":
            if command[i : i + 3] == "<<<":  # here-string, not a heredoc
                emit("<<<")
                i += 3
                continue
            match = _HEREDOC.match(command, i)
            if not match:
                raise _Unparsed("unsupported heredoc delimiter")
            strip_tabs, single, double, escaped, bare = match.groups()
            if bare is not None and not escaped:
                live_heredoc = True
            delimiter = next(d for d in (single, double, bare) if d is not None)
            heredocs.append((delimiter, bool(strip_tabs)))
            emit(match.group(0))
            i = match.end()
        elif ch == "\n":
            if heredocs:
                end = _skip_heredocs(command, i + 1, heredocs)
                body = command[i:end]
                # An unquoted delimiter leaves substitutions in the body live.
                emit(body, live_heredoc and bool(re.search(r"\$\(|`", body)))
                heredocs, live_heredoc = [], False
                i = end
            else:
                i += 1
            if stack:
                emit("\n")
            else:
                split("\n")
        elif not stack and two in ("&&", "||"):
            split(two)
            i += 2
        elif not stack and ch == ";":
            split(";")
            i += 1
        elif (
            not stack
            and ch == "&"
            and command[i + 1 : i + 2] != ">"  # &> redirect
            and (i == 0 or command[i - 1] not in "<>|")  # >& <& |&
        ):
            split("&")
            i += 1
        else:
            emit(ch)
            i += 1

    if stack or heredocs:
        raise _Unparsed("unbalanced quotes, substitution or heredoc")
    split("")
    return parts


def _split_naive(command: str) -> list[tuple[str, str, str]]:
    """Fallback split for a command _scan could not parse.

    Returns the whole command (which check_command splits the way the hook
    always has, on `&&`, `||` and `;`) plus every line and `&`-separated
    piece, so text that may or may not be a command is checked both ways.
    """
    tokens = re.split(r"\s*(&&|\|\||;|&|\n)\s*", command)
    pieces = [(tokens[i - 1] if i else "", tokens[i].strip()) for i in range(0, len(tokens), 2)]
    return [("", command, command)] + [(op, part, part) for op, part in pieces if part]


# Where a command name can start in `code`: after a separator, an opening
# group/substitution, or a word that takes a command.
_CMD_START = (
    r"(?:^|[\n;&|(){}`!]"
    r"|\b(?:then|do|else|elif|if|while|until|time|builtin|command|exec|eval)\s)"
    r"\s*(?:[A-Za-z_]\w*=\S*\s+)*"  # VAR=value prefixes
)
# A directory-changing command in command position.
_CD_COMMAND = re.compile(_CMD_START + r"(?:cd|pushd|popd)(?=$|[\s;&|(){}`<>])")
# A command that runs a string as shell code; with _CD_WORD it catches
# `eval "cd X"` and `bash -c "cd X && ..."`, whose cd is inside quotes.
_SHELL_COMMAND = re.compile(_CMD_START + r"(?:eval|bash|sh|zsh)(?=$|\s)")
_CD_WORD = re.compile(r"(?:^|[\s(){};&|`'\"])(?:cd|pushd|popd)(?=$|[\s(){};&|`'\"])")
# Subshells, groups, function definitions and control flow: a cd inside one
# may not run, or may not carry over to later commands.
_NOT_FLAT = re.compile(
    r"(?<!\$)[({]"
    r"|^\s*(?:if|then|elif|else|fi|for|while|until|do|done|case|esac|select|function)\b"
)
# Shell syntax that means a `cd` part is not a plain, standalone `cd <path>`.
_NOT_PLAIN_CD = re.compile(r"[|(){}<>$`*?\[]")


def _resolve_cd(part: str, base: str) -> str | None:
    """Return the directory a plain `cd` part moves to, or None if unknown.

    `base` is the directory before the cd.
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
    if not words or words[0] != "cd":
        return None
    args = [w for w in words[1:] if w not in ("--", "-L", "-P")]
    if len(args) > 1 or (args and args[0].startswith("-")):
        return None
    arg = os.path.expanduser(args[0] if args else "~")
    if arg.startswith("~") or (base == UNKNOWN_DIR and not os.path.isabs(arg)):
        return None
    return os.path.realpath(os.path.join(base, arg))


def _session_dir() -> str:
    try:
        return os.getcwd()
    except OSError:
        return UNKNOWN_DIR


class _DirTracker:
    """Tracks the directories each part of a compound command may run in.

    The result is a set because a cd may not have run: callers check every
    directory and block if any of them is on a protected branch. A directory
    is only dropped from the set when a plain `cd <path>` certainly ran:

    - The first command of an and-or list (after `;`, newline or `&`) runs.
    - `a && cd X && git ...`: git only runs if the cd did, so X is certain
      for the rest of the list. After the list (`a && cd X; git ...`) the cd
      may have been skipped, so the old directory is possible again.
    - After a `||`, any earlier part of the list may have been skipped.
    - A list ended by `&` runs in the background: bash runs all of it in a
      subshell, zsh only its last command. So a cd in it may or may not
      carry over, and the directory from before the list stays possible.
    - A cd that is not a plain `cd <path>`, or that comes after the first
      subshell, group, function or control-flow keyword in the command,
      makes the directory UNKNOWN_DIR.
    """

    def __init__(self, parsed: bool):
        # A command _scan could not parse gets no cd tracking at all.
        self.parsed = parsed
        self.dirs = {_session_dir()} if parsed else {UNKNOWN_DIR}
        self.list_start = self.dirs  # at the start of the current and-or list
        self.list_ends: set = set()  # every point the current list may stop at
        self.or_seen = False
        self.flat = True

    def step(self, op: str, raw: str, code: str) -> set:
        """Return the directories the part may run in, applying its own cd."""
        if not self.parsed:
            return self.dirs
        if op not in ("&&", "||"):  # a new and-or list starts here
            if op == "&":
                self.dirs = self.list_start | self.list_ends
            elif self.list_ends:
                self.dirs = self.list_ends
            self.list_start, self.list_ends, self.or_seen = self.dirs, set(), False
        self.or_seen = self.or_seen or op == "||"
        if self.or_seen:
            self.dirs = self.dirs | self.list_start | self.list_ends
        self.flat = self.flat and not _NOT_FLAT.search(code)
        if _CD_COMMAND.search(code) or (_SHELL_COMMAND.search(code) and _CD_WORD.search(raw)):
            self.dirs = self._after_cd(raw)
        self.list_ends = self.list_ends | self.dirs
        return self.dirs

    def _after_cd(self, raw: str) -> set:
        if not self.flat:
            return {UNKNOWN_DIR}
        new = set()
        for base in self.dirs:
            target = _resolve_cd(raw, base)
            if target is None:
                return {UNKNOWN_DIR}
            # A cd to a missing directory fails and leaves us where we were.
            new.add(target if os.path.isdir(target) else base)
        return new


def _git_dirs(cmd: str, dirs: set) -> list:
    """Directories to run branch detection in for one git command."""
    c = extract_git_cwd(cmd)  # `-C` on the git command beats the cd
    if c is None:
        return sorted(dirs)
    if os.path.isabs(c):
        return [c]
    return sorted({UNKNOWN_DIR if d == UNKNOWN_DIR else os.path.join(d, c) for d in dirs})


def check_command(command: str) -> str | None:
    """Return a reason string if the command should be blocked, None otherwise."""
    git_checks = [check_push, check_history_rewrite, check_destructive, check_branch_manipulation]
    gh_checks = [check_gh_commands]

    try:
        parts, parsed = _scan(command), True
    except Exception:  # _Unparsed, or a scanner bug: fail safe either way
        parts, parsed = _split_naive(command), False
    tracker = _DirTracker(parsed)

    for op, raw, code in parts:
        dirs = tracker.step(op, raw, code)
        # Within a part, split on && / || / ; wherever they appear (also
        # inside quotes and substitutions), as the hook did before it parsed
        # quotes. This keeps every check it used to make.
        for piece in re.split(r"&&|\|\||;", raw):
            cmd = " ".join(piece.split())

            if re.search(r"\bgit\b", cmd):
                # Normalize away global git options like -C, --git-dir, -c so
                # that `git -C /some/path push` is checked the same as `git push`.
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
                                    " (the working directory is unknown: the command"
                                    " changes directory in a way the hook cannot follow,"
                                    " or could not be parsed; use `git -C <path>` or a"
                                    " plain `cd <path> && git ...`)"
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
