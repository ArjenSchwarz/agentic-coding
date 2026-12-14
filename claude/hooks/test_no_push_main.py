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
#   P/main-repo (on main), P/feat-repo (on feature-x), P/plain (not a repo)
# {M}, {F}, {P} are absolute paths; "session" is the hook process cwd.
# (command, session, should_block). Session is "M", "F" or "P".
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
    ("cd ${{DIR}}/x && git rebase", "F", BLOCK),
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
            subprocess.run(
                ["git", "init", "-q", "-b", branch, path], check=True, env=git_env
            )
            subprocess.run(
                ["git", "-C", path, "commit", "-q", "--allow-empty", "-m", "i"],
                check=True, env=git_env,
            )
        os.mkdir(f"{root}/plain")
        os.environ["HOME"] = paths["M"]
        try:
            for template, session, expect_block in DIR_CASES:
                cmd = template.format(**paths)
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
    total = len(CASES) + len(DIR_CASES)

    if failures:
        print(f"FAILED {len(failures)}/{total}:")
        print("\n".join(failures))
        return 1
    print(f"ok — {total} cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
