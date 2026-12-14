#!/usr/bin/env python3
"""Tests for no-push-main.py.

Run: python3 claude/hooks/test_no_push_main.py

The module filename is hyphenated, so it is loaded via importlib. Branch
detection (get_current_branch) is monkeypatched so "while on <branch>" cases
are deterministic and need no real git repository.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "no_push_main", Path(__file__).with_name("no-push-main.py")
)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


REAL_GET_CURRENT_BRANCH = hook.get_current_branch


def check(cmd: str, current_branch: str = "feature-x") -> str | None:
    """Run check_command with get_current_branch pinned to current_branch."""
    hook.get_current_branch = lambda cwd=None: current_branch
    return hook.check_command(cmd)


# (command, current_branch, should_block)
BLOCK = True
ALLOW = False

CASES = [
    # --- direct/explicit pushes to main (already covered) ---
    ("git push origin main", "feature-x", BLOCK),
    ("git push", "main", BLOCK),
    ("git push -f", "main", BLOCK),
    ("git push --force origin main", "feature-x", BLOCK),
    ("git push -u origin main", "feature-x", BLOCK),
    ("git push origin feature:main", "feature-x", BLOCK),
    ("git push --delete origin main", "feature-x", BLOCK),
    ("git push origin :main", "feature-x", BLOCK),
    # --- newly closed bypasses ---
    ("git push origin +main", "feature-x", BLOCK),                 # force via + refspec
    ("git push origin HEAD:refs/heads/main", "feature-x", BLOCK),  # fully-qualified dest
    ("git push origin refs/heads/main", "feature-x", BLOCK),
    ("git push --mirror origin", "feature-x", BLOCK),              # pushes all refs
    ("git push --all origin", "feature-x", BLOCK),                 # pushes all branches
    ("git push origin HEAD", "main", BLOCK),                       # HEAD resolves to main
    ("git push --force origin HEAD:refs/heads/main", "feature-x", BLOCK),
    ("git -C /tmp/wt push origin +master", "feature-x", BLOCK),    # global opts + master
    # --- legitimate actions that MUST still pass ---
    ("git push origin feature-x", "feature-x", ALLOW),
    ("git push --force origin feature-x", "feature-x", ALLOW),
    ("git push origin +feature-x", "feature-x", ALLOW),           # force-push a feature branch
    ("git push --force-with-lease", "feature-x", ALLOW),
    ("git push origin HEAD", "feature-x", ALLOW),                 # HEAD resolves to feature
    ("git push origin HEAD:refs/heads/feature-x", "feature-x", ALLOW),
    ("git commit -m 'main fix'", "main", ALLOW),                  # not a push
    ("git status", "main", ALLOW),
]


# --- cd tracking (T-2625) ---------------------------------------------------
# These use throwaway git repos and the real branch detection, because the
# point is which directory the branch is read from. Layout under a temp dir P:
#   P/main-repo (on main), P/feat-repo (on feature-x); P itself is not a repo
# {M}, {F}, {P} are absolute paths; "session" is the hook process cwd.
# (command, session, should_block). Session is "M", "F" or "P".
# The shape Claude Code uses for commit messages.
HEREDOC_COMMIT = (
    "git commit -m \"$(cat <<'EOF'\nSummary\n\nRun cd into dir first, it's needed\nEOF\n)\""
)

DIR_CASES = [
    # false positive from the ticket: session on main, cd into a feature checkout
    ("cd {F} && git rebase origin/main", "M", ALLOW),
    ("cd {F} && git commit --amend", "M", ALLOW),
    ("cd {F} && git push", "M", ALLOW),
    # false negative from the ticket: session on a feature branch, cd into main
    ("cd {M} && git rebase origin/main", "F", BLOCK),
    ("cd {M} && git reset --hard origin/main", "F", BLOCK),
    ("cd {M} && git commit --amend", "F", BLOCK),
    ("cd {M} && git push", "F", BLOCK),
    ("cd {M}; git rebase", "F", BLOCK),
    ("cd {M}\ngit rebase", "F", BLOCK),
    ("cd {F}\ngit rebase", "M", ALLOW),
    # last cd wins; earlier parts do not leak
    ("cd {M} && cd {F} && git rebase", "M", ALLOW),
    ("cd {F} && cd {M} && git rebase", "F", BLOCK),
    ("git status && cd {F} && git rebase", "M", ALLOW),
    # relative paths resolve against the previous effective directory
    ("cd main-repo && git rebase", "P", BLOCK),
    ("cd feat-repo && git rebase", "P", ALLOW),
    ("cd {F} && cd ../main-repo && git rebase", "F", BLOCK),
    # ~ and bare cd (HOME is set to M by the test)
    ("cd ~ && git rebase", "F", BLOCK),
    ("cd && git rebase", "F", BLOCK),
    ("cd ~/ && git rebase", "F", BLOCK),
    # git -C on the same part still wins over the cd
    ("cd {F} && git -C {M} rebase", "F", BLOCK),
    ("cd {M} && git -C {F} rebase", "M", ALLOW),
    ("cd {P} && git -C main-repo rebase", "F", BLOCK),
    # cd that may not have run: check both directories
    ("cd {F} || git rebase", "M", BLOCK),
    ("cd {M} || git rebase", "F", BLOCK),
    ("git status || cd {F}; git rebase", "M", BLOCK),
    ("cd {P}/nope && git rebase", "M", BLOCK),
    ("cd {P}/nope; git rebase", "M", BLOCK),
    ("cd {P}/nope; git rebase", "F", ALLOW),
    # unresolvable target: cwd-dependent checks block, whatever the session
    ("cd $DIR && git rebase", "F", BLOCK),
    ("cd ${DIR}/x && git rebase", "F", BLOCK),
    ("cd $(git rev-parse --show-toplevel) && git rebase", "F", BLOCK),
    ("cd `pwd` && git rebase", "F", BLOCK),
    ("cd - && git rebase", "F", BLOCK),
    ("cd {P}/*-repo && git rebase", "F", BLOCK),
    ("cd {F} extra && git rebase", "F", BLOCK),
    ("pushd {F} && git rebase", "M", BLOCK),
    ("pushd {M} && git rebase", "F", BLOCK),
    ("popd && git rebase", "F", BLOCK),
    ("(cd {F} && git rebase)", "M", BLOCK),
    ("(cd {M} && git rebase)", "F", BLOCK),
    ("(cd {M}); git rebase", "F", BLOCK),
    ("cd {M} | git rebase", "F", BLOCK),
    # a later resolvable cd recovers from an unresolved one
    ("cd $DIR; cd {F} && git rebase", "M", ALLOW),
    # unresolved cd does not block commands that do not depend on the cwd
    ("cd $DIR && git status", "F", ALLOW),
    ("cd $DIR && git push origin feature-x", "F", ALLOW),
    ("cd $DIR && git push origin main", "F", BLOCK),
    ("cd $DIR && ls", "F", ALLOW),
    # cd into a directory that is not a repo: git has no branch there
    ("cd {P} && git rebase", "M", ALLOW),

    # --- a cd that may not have run keeps the old directory (PR #13 review) ---
    # Each of these really runs git on main, and the hook blocked them before
    # it followed cd.
    ("false && cd {F}; git rebase origin/main", "M", BLOCK),
    ("[ -d /nonexistent ] && cd {F}; git rebase origin/main", "M", BLOCK),
    ("true && cd {F}\ngit rebase", "M", BLOCK),
    ("true || cd {F} && git rebase", "M", BLOCK),
    ("git status && cd {F} && false || true && git rebase", "M", BLOCK),
    # backgrounded: bash runs the whole list in a subshell, zsh its last command
    ("cd {F} & git rebase origin/main", "M", BLOCK),
    ("cd {F} & git reset --hard HEAD~1", "M", BLOCK),
    ("cd {F} &\ngit rebase", "M", BLOCK),
    ("cd {F} && true & git rebase", "M", BLOCK),
    ("cd {F} && git status & git rebase", "M", BLOCK),
    ("cd {M} && true & git rebase", "F", BLOCK),
    # subshells, groups, functions and control flow: cd is not followed
    ("cd {F} | cat; git rebase", "M", BLOCK),
    ("(cd {F} &); git rebase", "M", BLOCK),
    ("(\ncd {F}\n)\ngit rebase", "M", BLOCK),
    ("(true; cd {F}; true); git rebase", "M", BLOCK),
    ("if false; then\ncd {F}\nfi\ngit rebase", "M", BLOCK),
    ("f() { true; cd {F}; }; git rebase", "M", BLOCK),
    ("{ cd {M}; }; git rebase", "F", BLOCK),
    ("for d in a b; do cd $d; git push; done", "F", BLOCK),
    # cd behind another command word, or inside a string that is run
    ("builtin cd {F} && git rebase", "M", BLOCK),
    ("builtin cd {M} && git rebase", "F", BLOCK),
    ("X=1 cd {M} && git rebase", "F", BLOCK),
    ("cd {F} && eval \"cd {M}\" && git rebase", "M", BLOCK),
    ("eval \"cd {M}\" && git rebase", "F", BLOCK),
    ("bash -c \"cd {M} && git rebase\"", "F", BLOCK),
    ("x=$(cd {M} && git rebase)", "F", BLOCK),
    ("echo \"$(cd {M} && git rebase)\"", "F", BLOCK),
    ("cat <<EOF\n$(cd {M} && git rebase)\nEOF", "F", BLOCK),
    # a cd that certainly ran is still followed
    ("git fetch && cd {F} && git rebase origin/main", "M", ALLOW),
    ("cd {F} && git rebase &", "M", ALLOW),
    ("cd {F}; git fetch || true; git rebase origin/main", "M", ALLOW),
    ("cd '{F}' && git rebase", "M", ALLOW),
    ("cd \"{F}\" && git rebase", "M", ALLOW),
    ("cd {F} && for f in a b; do echo $f; done && git push", "M", ALLOW),
    # backslash-newline joins lines
    ("git reset \\\n--hard", "M", BLOCK),
    ("git push \\\n  origin main", "F", BLOCK),

    # --- the words cd/pushd/popd as text are not a cd (PR #13 review) ---
    ('git commit -m "fix cd handling" && git push', "F", ALLOW),
    ('git commit -m "fix cd handling" && git push', "M", BLOCK),
    ("git commit -m 'bump' -m 'uses pushd in script' && git push", "F", ALLOW),
    ("git add . && git commit -m 'Update cd hook' && git push -u origin HEAD", "F", ALLOW),
    ("git add . && git commit -m 'Update cd hook' && git push -u origin HEAD", "M", BLOCK),
    ("echo 'run cd x'; git push", "F", ALLOW),
    ("echo 'run cd x'; git push", "M", BLOCK),
    ("echo cd && git push", "F", ALLOW),
    ("grep -rn cd . ; git push", "F", ALLOW),
    ("# it's a comment about cd\ngit push", "F", ALLOW),
    ("# don't\ncd {F}\ngit rebase origin/main", "M", ALLOW),
    ("git push origin main # comment", "F", BLOCK),
    # multi-line messages and heredoc bodies are text, not commands
    (HEREDOC_COMMIT + " && git push", "F", ALLOW),
    (HEREDOC_COMMIT + " && git push", "M", BLOCK),
    (HEREDOC_COMMIT + " --amend", "M", BLOCK),
    ("cd {F} && " + HEREDOC_COMMIT + " && git push", "M", ALLOW),
    ('git commit -m "subject\n\ngit push origin main\ncd {M}\ngit rebase" && git push', "F", ALLOW),
    ("git commit -m 'subject\n\ngit push origin main\ncd {M}\ngit rebase' && git push", "F", ALLOW),
    ('git commit --amend -m "subject\n\nbody"', "M", BLOCK),
    ("git commit -F - <<'EOF'\nsubject\n\ncd {M}\ngit rebase\ngit push origin main\nEOF", "F", ALLOW),
    ("cat > /dev/null <<EOF\ncd {M} and it's\nEOF\ngit push", "F", ALLOW),
    ("cat > /dev/null <<-'EOF'\n\tcd {M}\n\tEOF\ngit push", "F", ALLOW),
    # & inside redirects and quotes does not split
    ('git commit -m "see https://x.y/?a=1&b=2" && git push', "F", ALLOW),
    ('git commit -m "see https://x.y/?a=1&b=2" && git push', "M", BLOCK),
    ("git status 2>&1 | head && git push", "F", ALLOW),
    ("git status 2>&1 | head && git push", "M", BLOCK),
    ("git push 2>&1", "F", ALLOW),
    ("git push 2>&1", "M", BLOCK),
    ("git rebase >&2", "F", ALLOW),
    ("git rebase >&2", "M", BLOCK),
    ("git commit --amend &>/dev/null", "F", ALLOW),
    ("git commit --amend &>/dev/null", "M", BLOCK),
    ("git push origin HEAD:main & git status", "F", BLOCK),
    # a command that cannot be parsed: the directory is unknown, every line
    # is checked
    ('echo "unterminated\ncd {F}\ngit rebase', "M", BLOCK),
    ('echo "unterminated && git push', "F", BLOCK),
    ("cat <<EOF\nnever closed\ngit rebase", "F", BLOCK),
    ('echo "unterminated\ngit push origin main', "F", BLOCK),
    ('echo "unterminated\ngit push origin feature-x', "F", ALLOW),
    ("echo 'unterminated; git status", "F", ALLOW),
]


def run_dir_cases() -> list[str]:
    failures = []
    hook.get_current_branch = REAL_GET_CURRENT_BRANCH
    old_cwd, old_home = os.getcwd(), os.environ.get("HOME")
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        paths = {"M": f"{root}/main-repo", "F": f"{root}/feat-repo", "P": root}
        for path, branch in ((paths["M"], "main"), (paths["F"], "feature-x")):
            os.mkdir(path)
            # symbolic-ref instead of `init -b` (git >= 2.28); the -c options
            # keep a system or global config from breaking the commit.
            for args in (
                ["init", "-q"],
                ["symbolic-ref", "HEAD", f"refs/heads/{branch}"],
                ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                 "commit", "-q", "--allow-empty", "-m", "i"],
            ):
                subprocess.run(["git", "-C", path, *args], check=True, env=git_env)
        os.environ["HOME"] = paths["M"]
        try:
            for template, session, expect_block in DIR_CASES:
                cmd = template
                for key, path in paths.items():
                    cmd = cmd.replace("{" + key + "}", path)
                os.chdir(paths[session])
                blocked = hook.check_command(cmd) is not None
                if blocked != expect_block:
                    failures.append(
                        f"  {template!r} from session {session}: expected "
                        f"{'BLOCK' if expect_block else 'ALLOW'}, got "
                        f"{'BLOCK' if blocked else 'ALLOW'}"
                    )
        finally:
            os.chdir(old_cwd)
            if old_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old_home
    return failures


def run_scanner_failure_case() -> list[str]:
    """A bug in the scanner must fail safe: the directory becomes unknown.

    Runs outside any repo with the real branch detection, so only the
    unknown directory can make `git rebase` block.
    """
    real_scan, old_cwd = hook._scan, os.getcwd()

    def broken_scan(command):
        raise RuntimeError("scanner bug")

    hook._scan = broken_scan
    hook.get_current_branch = REAL_GET_CURRENT_BRANCH
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            if hook.check_command("git rebase") is None:
                failures.append("  scanner failure: expected 'git rebase' to BLOCK")
            if hook.check_command("git status") is not None:
                failures.append("  scanner failure: expected 'git status' to ALLOW")
        finally:
            os.chdir(old_cwd)
            hook._scan = real_scan
    return failures


def main() -> int:
    failures = []
    for cmd, branch, expect_block in CASES:
        reason = check(cmd, branch)
        blocked = reason is not None
        if blocked != expect_block:
            failures.append(
                f"  {cmd!r} on {branch!r}: expected "
                f"{'BLOCK' if expect_block else 'ALLOW'}, got "
                f"{'BLOCK (' + reason + ')' if blocked else 'ALLOW'}"
            )

    failures += run_dir_cases()
    failures += run_scanner_failure_case()
    total = len(CASES) + len(DIR_CASES) + 1

    if failures:
        print(f"FAILED {len(failures)}/{total}:")
        print("\n".join(failures))
        return 1
    print(f"ok — {total} cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
