#!/usr/bin/env python3
"""Tests for no-push-main.py.

Run: python3 claude/hooks/test_no_push_main.py

The module filename is hyphenated, so it is loaded via importlib.

- CASES pin get_current_branch, so "while on <branch>" needs no repository.
- DIR_CASES use throwaway git repos and the real branch detection, because the
  point is which directory the branch is read from.
- The differential test runs the hook from before T-2625 next to the current
  one. The old hook is the frozen copy in testdata/ (byte-identical to
  claude/hooks/no-push-main.py at commit 0fe6ca8; do not edit it). A frozen
  copy is used instead of `git show origin/main:...` because origin/main
  becomes the new hook once this change is merged.
"""

from __future__ import annotations

import importlib.util
import itertools
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = _load("no_push_main", "no-push-main.py")
old_hook = _load("no_push_main_old", "testdata/no-push-main.before-T-2625.py")

REAL_GET_CURRENT_BRANCH = hook.get_current_branch
REAL_OLD_GET_CURRENT_BRANCH = old_hook.get_current_branch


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


# --- which directory a git command runs in (T-2625) ---------------------------
# Layout under a temp dir P (not a repo):
#   {M} = P/main-repo (on main)          {F} = P/feat-repo (on feature-x)
#   {S} = P/feat repo (feature-x, space) {F}/sub: a plain subdirectory
#   {M}/link -> {F}/sub (symlink)
#   {A} = P/tag-repo: on main, with a tag that is also named main
#   {U} = P/new-repo: on main, no commit yet   {D} = P/detached-repo: detached HEAD
# HOME is {M}. "session" is the hook process cwd, one of the keys above or "SUB".
# (command, session, should_block)

# The shape Claude Code uses for commit messages.
HEREDOC_COMMIT = (
    "git commit -m \"$(cat <<'EOF'\nSummary\n\nRun cd into dir first, it's needed\nEOF\n)\""
)

DIR_CASES = [
    # ===== Tier A: a plain && chain, every cd followed exactly =====
    # false positive from the ticket: session on main, cd into a feature checkout
    ("cd {F} && git rebase origin/main", "M", ALLOW),
    ("cd {F} && git commit --amend", "M", ALLOW),
    ("cd {F} && git push", "M", ALLOW),
    ("cd {F} && git reset --hard origin/main", "M", ALLOW),
    ("cd {F} && git push -u origin HEAD", "M", ALLOW),
    ("cd {F} && git restore .", "M", ALLOW),
    # false negative from the ticket: session on a feature branch, cd into main
    ("cd {M} && git rebase origin/main", "F", BLOCK),
    ("cd {M} && git reset --hard origin/main", "F", BLOCK),
    ("cd {M} && git commit --amend", "F", BLOCK),
    ("cd {M} && git push", "F", BLOCK),
    ("cd {M} && git push -u origin HEAD", "F", BLOCK),
    ("cd {M} && git clean -fd", "F", BLOCK),
    # last cd wins; a cd after other commands still counts
    ("cd {M} && cd {F} && git rebase", "M", ALLOW),
    ("cd {F} && cd {M} && git rebase", "F", BLOCK),
    ("git status && cd {F} && git rebase", "M", ALLOW),
    ("git fetch && cd {F} && git rebase origin/main", "M", ALLOW),
    ("cd {F} && git fetch origin && git rebase origin/main && git push --force-with-lease", "M", ALLOW),
    ("git push && cd {F}", "M", BLOCK),                 # the push runs before the cd
    ("cd {F}&&git rebase", "M", ALLOW),
    ("  cd\t{F}  &&  git   rebase  ", "M", ALLOW),
    # relative paths resolve against the directory in effect
    ("cd ./main-repo && git rebase", "P", BLOCK),
    ("cd ./feat-repo && git rebase", "P", ALLOW),
    ("cd ../feat-repo && git rebase x", "M", ALLOW),
    ("cd ../main-repo && git rebase x", "F", BLOCK),
    ("cd {F} && cd ../main-repo && git rebase", "F", BLOCK),
    ("cd {M} && cd ../feat-repo && git rebase", "M", ALLOW),
    ("cd {F} && cd .. && cd ./main-repo && git rebase", "F", BLOCK),
    ("cd {F}/.. && git rebase", "M", ALLOW),            # P is not a repo
    ("cd .. && git rebase x", "SUB", ALLOW),            # {F}/sub -> {F}
    ("cd . && git rebase", "M", BLOCK),
    # ~ and ~/x via $HOME (HOME is {M})
    ("cd ~ && git rebase", "F", BLOCK),
    ("cd ~/ && git rebase", "F", BLOCK),
    ("cd ~/../feat-repo && git rebase", "M", ALLOW),
    # quoted paths
    ("cd '{F}' && git rebase", "M", ALLOW),
    ("cd \"{F}\" && git rebase", "M", ALLOW),
    ("cd '{S}' && git rebase x", "M", ALLOW),
    ("cd \"{S}\" && git commit --amend", "M", ALLOW),
    ("cd '{M}' && git rebase", "F", BLOCK),
    ("cd \"{M}\" && git rebase", "S", BLOCK),
    # git -C on the same command still wins over the cd
    ("cd {F} && git -C {M} rebase", "F", BLOCK),
    ("cd {M} && git -C {F} rebase", "M", ALLOW),
    ("cd {P} && git -C main-repo rebase", "F", BLOCK),
    ("cd {P} && git -C feat-repo rebase", "M", ALLOW),
    ("cd {F} && git -C ../main-repo push", "F", BLOCK),
    ("git -C {F} rebase x", "M", ALLOW),
    ("git -C {M} rebase x", "F", BLOCK),
    ("git -C {F} add -A && git -C {F} commit -m \"fix cd handling\" && git -C {F} push", "M", ALLOW),
    # cd into a directory that is not a repo: git has no branch there
    ("cd {P} && git rebase", "M", ALLOW),
    # Branch detection in the tracked directory (round 4 review). With a tag
    # named main, `rev-parse --abbrev-ref HEAD` prints `heads/main`.
    ("cd {A} && git rebase", "M", BLOCK),
    ("cd {A} && git rebase", "F", BLOCK),
    ("cd {A} && git commit --amend", "F", BLOCK),
    ("cd {A} && git push", "F", BLOCK),
    ("cd {A} && git push origin HEAD", "F", BLOCK),
    ("cd {A} && git reset --hard", "F", BLOCK),
    ("git -C {A} rebase x", "F", BLOCK),
    ("git rebase", "A", BLOCK),                         # the old hook allows this one
    ("cd {F} && git rebase", "A", ALLOW),
    # main without a commit yet is main
    ("cd {U} && git reset --hard", "F", BLOCK),
    ("cd {U} && git push", "M", BLOCK),
    ("git clean -fd", "U", BLOCK),                      # the old hook allows this one
    # a detached HEAD is on no branch, as before
    ("cd {D} && git rebase x", "M", ALLOW),
    ("cd {D} && git push origin HEAD", "M", ALLOW),
    ("git rebase x", "D", ALLOW),
    ("cd {M} && git rebase x", "D", BLOCK),
    # The branch read in the tracked directory only holds while no earlier
    # git command in the chain can switch branches (round 3 review). After one
    # that can, later branch-dependent commands block from any session.
    ("cd {F} && git checkout main && git rebase origin/main", "M", BLOCK),
    ("cd {F} && git switch main && git push", "M", BLOCK),
    ("cd {F} && git checkout main && git reset --hard origin/main", "M", BLOCK),
    ("cd {F} && git checkout --ignore-other-worktrees main && git rebase x", "M", BLOCK),
    ("cd {F} && git checkout -B main && git push", "M", BLOCK),
    ("cd {F} && git branch -m main && git push", "M", BLOCK),
    ("cd {F} && git symbolic-ref HEAD refs/heads/main && git push", "M", BLOCK),
    ("cd {F} && git checkout main && git push", "S", BLOCK),
    ("cd {F} && git switch main && git commit --amend", "F", BLOCK),
    ("cd {F} && git checkout main && git add . && git commit -m x && git push", "M", BLOCK),
    ("git checkout main && cd {F} && git push", "M", BLOCK),
    ("cd {F} && git -C {F} checkout main && git push", "M", BLOCK),
    ("cd {F} && git 'checkout' main && git push", "M", BLOCK),
    ("cd {F} && git --no-pager log && git push", "M", BLOCK),      # option before the subcommand
    ("cd {F} && git lg && git push", "M", BLOCK),                  # unknown subcommand or alias
    ("cd {F} && git reset --hard origin/main && git push --force-with-lease", "M", BLOCK),
    ("cd {F} && git worktree add ../x && git push", "M", BLOCK),
    ("cd {F} && git checkout -b topic && git push -u origin HEAD", "M", BLOCK),
    # ... what does not depend on the branch still passes
    ("cd {F} && git checkout -b topic && git push -u origin topic", "M", ALLOW),
    ("cd {F} && git checkout main && git status", "M", ALLOW),
    # the first git command after the cd has no earlier git command
    ("cd {F} && git reset --hard origin/main", "M", ALLOW),
    ("cd {F} && git checkout .", "M", ALLOW),
    # commands that cannot switch branches keep the tracking exact
    ("cd {F} && git fetch && git rebase origin/main && git push --force-with-lease", "M", ALLOW),
    ("cd {F} && git add . && git commit -m \"x\" && git push", "M", ALLOW),
    ("cd {F} && git pull --rebase && git push", "M", ALLOW),
    ("cd {F} && git merge origin/main && git push", "M", ALLOW),
    ("cd {F} && git -C {F} status && git push", "M", ALLOW),
    ("cd {F} && git status && git diff && git log -1 && git show && git commit --amend", "M", ALLOW),
    ("cd {M} && git fetch && git rebase origin/main", "F", BLOCK),
    # stash: everything but `stash branch`, which checks out a new branch
    ("cd {F} && git stash && git rebase origin/main && git stash pop", "M", ALLOW),
    ("cd {F} && git stash && git rebase origin/main && git stash pop && git push", "M", ALLOW),
    ("cd {F} && git stash branch main && git push", "M", BLOCK),
    ("cd {F} && git stash 'branch' main && git push", "M", BLOCK),
    # rebase: only `git rebase <upstream>`. With a second argument it switches
    # to that branch, so it is not exact itself either.
    ("cd {F} && git rebase origin/main main", "M", BLOCK),
    ("cd {F} && git rebase origin/main main && git push", "M", BLOCK),
    ("cd {F} && git rebase --onto a b main", "M", BLOCK),
    ("cd {F} && git rebase --continue", "M", BLOCK),
    ("cd {F} && git rebase -i origin/main && git push", "M", BLOCK),
    ("cd {F} && git rebase 'origin/main' && git push", "M", BLOCK),
    ("git -C {F} rebase --continue", "M", ALLOW),                  # no cd: as before
    # without a cd nothing changes: the session directory, as before
    ("git checkout -b topic && git push -u origin HEAD", "F", ALLOW),
    ("git checkout -b topic && git commit --amend", "F", ALLOW),
    # the words cd/pushd/popd as text in a plain chain are not a cd
    ('git commit -m "fix cd handling" && git push', "F", ALLOW),
    ('git commit -m "fix cd handling" && git push', "M", BLOCK),
    ("git commit -m 'bump' -m 'uses pushd in script' && git push", "F", ALLOW),
    ("git add . && git commit -m 'Update cd hook' && git push -u origin HEAD", "F", ALLOW),
    ("git add . && git commit -m 'Update cd hook' && git push -u origin HEAD", "M", BLOCK),
    ("echo cd && git push", "F", ALLOW),
    ("echo cd && git push", "M", BLOCK),
    ('git commit -m "see https://x.y/?a=1&b=2" && git push', "F", ALLOW),
    ('git commit -m "see https://x.y/?a=1&b=2" && git push', "M", BLOCK),
    ("cd {F} && git commit -m \"fix cd handling; see notes\" && git push", "M", ALLOW),
    # a quoted string may span lines: it is still one word
    ('git commit -m "subject\n\ngit push origin main\ncd {M}\ngit rebase" && git push', "F", ALLOW),
    ("git commit -m 'subject\n\ngit push origin main\ncd {M}\ngit rebase' && git push", "F", ALLOW),
    ('git commit -m "subject\n\nMention cd here" && git push', "M", BLOCK),
    ('git commit --amend -m "subject\n\nbody"', "M", BLOCK),
    ('cd {F} && git commit --amend -m "subject\n\nbody"', "M", ALLOW),
    ('cd "{F}\n" && git rebase', "M", BLOCK),           # no such directory
    # after a cd, a command that is not `git ...` itself has an unknown
    # directory: whatever git operation its text mentions is run by something else
    ("cd {F} && nice git rebase x", "M", BLOCK),
    ("cd {F} && python3 -c \"import os; os.system('cd {M} && git rebase x')\"", "M", BLOCK),
    ("cd {F} && find {M} -maxdepth 0 -execdir git rebase x +", "M", BLOCK),
    ("cd {F} && echo \"git rebase\"", "F", BLOCK),
    # once a chain contains anything but `cd` and `git` (it could be a function
    # or alias that changes directory), a git command after a `cd` has to pass
    # against the tracked directory and the session directory
    ("cd {F} && z main && git rebase x", "M", BLOCK),
    ("cd {F} && make test && git push", "M", BLOCK),
    ("cd {F} && echo \"git status\" && git push", "M", BLOCK),
    ("make test && cd {F} && git push", "M", BLOCK),
    ("cd {M} && true && git rebase x", "F", BLOCK),
    ("cd {M} && make test && git push", "F", BLOCK),
    ("cd '{S}' && make test && git push", "F", ALLOW),
    ("cd {F} && echo \"git status\" && git push", "S", ALLOW),
    ("cd {P} && true && git -C {F} push", "M", ALLOW),           # -C names the directory
    ("cd {F} && true && git -C ../main-repo push", "S", BLOCK),
    ("cd {F} && make test && git push origin feature-x", "M", ALLOW),
    ("cd {F} && git add . && git commit -m \"x\" && git push", "M", ALLOW),
    ("nice git rebase x", "F", ALLOW),                  # no cd: the session, as before
    ("nice git rebase x", "M", BLOCK),

    # ===== near-misses: not a plain chain, so Tier B =====
    # Tier B from a session on main: the hook from before T-2625 decides
    ("cd {F}; git rebase", "M", BLOCK),
    ("cd {F}\ngit rebase", "M", BLOCK),
    ("cd {F} || git rebase", "M", BLOCK),
    ("cd {F} & git rebase origin/main", "M", BLOCK),
    ("cd {F} && git rebase &", "M", BLOCK),
    ("cd {F} | cat; git rebase", "M", BLOCK),
    ("cd $DIR && git rebase", "M", BLOCK),
    ("cd {F}\\ && git rebase", "M", BLOCK),
    ("FOO=1 cd {F} && git rebase", "M", BLOCK),
    ("cd - && git rebase", "M", BLOCK),
    ("cd {P}/nope && git rebase", "M", BLOCK),
    ("cd {P}/nope; git rebase", "M", BLOCK),
    ("cd {F} extra && git rebase", "M", BLOCK),
    ("cd -P {F} && git rebase", "M", BLOCK),
    ("cd -- {F} && git rebase", "M", BLOCK),
    ("cd && git rebase", "M", BLOCK),
    ("cd feat-repo && git rebase", "P", BLOCK),          # bare relative path: CDPATH
    ("cd main-repo && git rebase", "P", BLOCK),
    ("cd ~root && git rebase", "M", BLOCK),
    ("cd {P}/*-repo && git rebase", "M", BLOCK),
    ("cd {F} && git rebase > /dev/null", "M", BLOCK),
    ("cd {F} && git rebase # onto main", "M", BLOCK),
    ("cd {F}'' && git rebase", "M", BLOCK),             # adjacent quoted pieces
    ("'cd' {F} && git rebase", "M", BLOCK),
    ("cd {F} && git -C \"{F}\" rebase", "M", BLOCK),    # quoted -C path
    ("cd {F} && git -C ~/ rebase", "M", BLOCK),
    ("cd {F} && git -C {F} -C ../main-repo rebase", "M", BLOCK),
    ("cd {F} && git commit --amend -C HEAD", "M", BLOCK),
    ("cd {F} && git --no-pager -C {F} rebase", "M", BLOCK),
    # wrappers and shell state changes
    ("builtin cd {F} && git rebase", "M", BLOCK),
    ("command cd {F} && git rebase", "M", BLOCK),
    ("time cd {F} && git rebase", "M", BLOCK),
    ("pushd {F} && git rebase", "M", BLOCK),
    ("cd {F} && popd && git rebase", "M", BLOCK),
    ("cd {F} && chdir {M} && git rebase", "M", BLOCK),
    ("cd {F} && eval \"cd {M}\" && git rebase", "M", BLOCK),
    ("cd {F} && source ./env.sh && git rebase", "M", BLOCK),
    ("cd {F} && env -C {M} git rebase x", "M", BLOCK),
    ("cd {F} && sudo git rebase", "M", BLOCK),
    ("cd {F} && unset HOME && cd ~ && git rebase", "M", BLOCK),
    ("cd {F} && export HOME={F} && cd ~ && git rebase", "M", BLOCK),
    ("cd {F} && disable cd && cd {F} && git rebase", "M", BLOCK),
    ("export GIT_DIR={M}/.git && cd {F} && git rebase x", "M", BLOCK),
    # round 1 review: a cd that may not have run
    ("false && cd {F}; git rebase origin/main", "M", BLOCK),
    ("[ -d /nonexistent ] && cd {F}; git rebase origin/main", "M", BLOCK),
    ("true && cd {F}\ngit rebase", "M", BLOCK),
    ("true || cd {F} && git rebase", "M", BLOCK),
    ("git status || cd {F}; git rebase", "M", BLOCK),
    ("git status && cd {F} && false || true && git rebase", "M", BLOCK),
    ("cd {F} & git reset --hard HEAD~1", "M", BLOCK),
    ("cd {F} &\ngit rebase", "M", BLOCK),
    ("cd {F} && true & git rebase", "M", BLOCK),
    ("cd {F} && git status & git rebase", "M", BLOCK),
    ("(cd {F} &); git rebase", "M", BLOCK),
    ("(cd {F} && git rebase)", "M", BLOCK),
    ("(\ncd {F}\n)\ngit rebase", "M", BLOCK),
    ("(true; cd {F}; true); git rebase", "M", BLOCK),
    ("if false; then\ncd {F}\nfi\ngit rebase", "M", BLOCK),
    ("f() { true; cd {F}; }; git rebase", "M", BLOCK),
    ("git reset \\\n--hard", "M", BLOCK),
    # round 2 review: the scanner bug and the GIT_DIR / --git-dir regressions
    ("cd ../feat-repo && echo \\$'a\\' && cd ../main-repo && git rebase x && echo \\$'b\\'", "M", BLOCK),
    ("cd ../feat-repo && GIT_DIR=../main-repo/.git git rebase x", "M", BLOCK),
    ("cd ../feat-repo && git --git-dir=../main-repo/.git rebase x", "M", BLOCK),
    ("cd {F} && git --work-tree={M} --git-dir={M}/.git rebase x", "M", BLOCK),
    ("cd() { :; }\ncd ../feat-repo && git rebase x", "M", BLOCK),
    ("shopt -s expand_aliases\nalias cd=true\ncd ../feat-repo && git rebase x", "M", BLOCK),
    ("cd \x00 && git rebase x", "M", BLOCK),
    ("cd \"{F}\x00\" && git rebase x", "M", BLOCK),

    # ===== Tier B, directory unknown: cwd-dependent checks block =====
    # (session on a feature branch; the hook from before T-2625 allows these)
    ("cd {M}; git rebase", "F", BLOCK),
    ("cd {M}\ngit rebase", "F", BLOCK),
    ("cd {M} || git rebase", "F", BLOCK),
    ("cd {M} | git rebase", "F", BLOCK),
    ("cd {M} && true & git rebase", "F", BLOCK),
    ("cd {M} && git rebase x > /dev/null", "F", BLOCK),
    ("cd && git rebase", "F", BLOCK),
    ("cd $DIR && git rebase", "F", BLOCK),
    ("cd ${DIR}/x && git rebase", "F", BLOCK),
    ("cd $(git rev-parse --show-toplevel) && git rebase", "F", BLOCK),
    ("cd `pwd` && git rebase", "F", BLOCK),
    ("cd - && git rebase", "F", BLOCK),
    ("cd {P}/*-repo && git rebase", "F", BLOCK),
    ("cd {F} extra && git rebase", "F", BLOCK),
    ("cd -P {M} && git rebase", "F", BLOCK),
    ("cd ~root && git rebase", "F", BLOCK),
    ("\\cd {M} && git rebase", "F", BLOCK),
    ("pushd {M} && git rebase", "F", BLOCK),
    ("popd && git rebase", "F", BLOCK),
    ("chdir {M} && git rebase", "F", BLOCK),
    ("(cd {M} && git rebase)", "F", BLOCK),
    ("(cd {M}); git rebase", "F", BLOCK),
    ("{ cd {M}; }; git rebase", "F", BLOCK),
    ("for d in a b; do cd $d; git push; done", "F", BLOCK),
    ("builtin cd {M} && git rebase", "F", BLOCK),
    ("command cd {M} && git rebase", "F", BLOCK),
    ("X=1 cd {M} && git rebase", "F", BLOCK),
    ("env cd {M} && git rebase", "F", BLOCK),
    ("time cd {M} && git rebase", "F", BLOCK),
    ("eval \"cd {M}\" && git rebase", "F", BLOCK),
    ("bash -c \"cd {M} && git rebase\"", "F", BLOCK),
    ("bash -c 'cd ../main-repo && git rebase'", "F", BLOCK),
    ("x=$(cd {M} && git rebase)", "F", BLOCK),
    ("echo \"$(cd {M} && git rebase)\"", "F", BLOCK),
    ("cat <<EOF\n$(cd {M} && git rebase)\nEOF", "F", BLOCK),
    ("cd ../main-repo && echo \\$'a\\' && git rebase x", "F", BLOCK),
    ("GIT_DIR={M}/.git git rebase x", "F", BLOCK),
    ("GIT_WORK_TREE={M} GIT_DIR={M}/.git git commit --amend", "F", BLOCK),
    ("git --git-dir={M}/.git rebase x", "F", BLOCK),
    ("git --git-dir {M}/.git --work-tree {M} reset --hard", "F", BLOCK),
    ("cd ../feat-repo && GIT_DIR=../main-repo/.git git rebase x", "F", BLOCK),
    ("cd {M} && git -C \"{F}\" rebase", "F", BLOCK),
    ("cd {M}; git push -u origin HEAD", "F", BLOCK),
    ("cd {M}; git restore .", "F", BLOCK),
    # git -C does not rescue an unknown directory: run the git command on its own
    ("cd {M}; git -C {F} rebase x", "F", BLOCK),
    # the same checks block when the cd really leads to a feature branch:
    # accepted false positives (the previous head of this PR allowed them)
    ("cd {P}/nope; git rebase", "F", BLOCK),
    ("cd feat-repo && git rebase", "P", BLOCK),
    ("cd $DIR; cd {F} && git rebase", "M", BLOCK),
    ("cd {F}; git fetch || true; git rebase origin/main", "M", BLOCK),
    ("cd {F} && for f in a b; do echo $f; done && git push", "M", BLOCK),
    ("# don't\ncd {F}\ngit rebase origin/main", "M", BLOCK),
    ("cd \"$(git rev-parse --show-toplevel)\" && git push -u origin HEAD", "F", BLOCK),
    ("cd \"$REPO\" && git restore .", "F", BLOCK),
    ("x=$(cd sub && pwd) && git push", "F", BLOCK),
    ("echo $(cd sub && pwd); git push", "F", BLOCK),
    ("for d in sub; do cd $d && git commit --amend --no-edit; cd ..; done", "F", BLOCK),
    ("( cd sub && make ) && git push", "F", BLOCK),
    ("cd sub && git push", "F", BLOCK),
    # ... and when `cd` is only a word in text next to a cwd-dependent command
    ("echo 'run cd x'; git push", "F", BLOCK),
    ("grep -rn cd . ; git push", "F", BLOCK),
    (HEREDOC_COMMIT + " && git push", "F", BLOCK),
    ("cd {F} && " + HEREDOC_COMMIT + " && git push", "M", BLOCK),
    ("git commit -F - <<'EOF'\nsubject\n\ncd {M}\ngit rebase\ngit push origin main\nEOF", "F", BLOCK),
    ('echo "unterminated\ncd {F}\ngit rebase', "M", BLOCK),

    # ===== Tier B: what does not depend on the directory is unaffected =====
    ("cd $DIR && git status", "F", ALLOW),
    ("cd $DIR && git push origin feature-x", "F", ALLOW),
    ("cd $DIR && git push origin main", "F", BLOCK),
    ("cd $DIR && ls", "F", ALLOW),
    ("cd sub && git status", "F", ALLOW),
    ("( cd sub && make )", "F", ALLOW),
    (HEREDOC_COMMIT, "F", ALLOW),
    (HEREDOC_COMMIT + " && git push -u origin feature-x", "F", ALLOW),
    ("cd {F} && " + HEREDOC_COMMIT, "M", ALLOW),
    ("GIT_DIR={M}/.git git status", "F", ALLOW),
    ("GIT_DIR={M}/.git git push origin feature-x", "F", ALLOW),

    # ===== Tier B without any directory change: the hook from before T-2625 =====
    ("echo 'run it'; git push", "F", ALLOW),
    ("echo 'run cd x'; git push", "M", BLOCK),
    (HEREDOC_COMMIT + " && git push", "M", BLOCK),
    (HEREDOC_COMMIT + " --amend", "M", BLOCK),
    ("git commit -m \"$(cat <<'EOF'\nSummary\n\nBody\nEOF\n)\" && git push", "F", ALLOW),
    ("git commit -F - <<'EOF'\nsubject\n\ngit push origin main\nEOF", "F", ALLOW),
    ("git status 2>&1 | head && git push", "F", ALLOW),
    ("git status 2>&1 | head && git push", "M", BLOCK),
    ("git push 2>&1", "F", ALLOW),
    ("git push 2>&1", "M", BLOCK),
    ("git rebase >&2", "F", ALLOW),
    ("git rebase >&2", "M", BLOCK),
    ("git commit --amend &>/dev/null", "F", ALLOW),
    ("git commit --amend &>/dev/null", "M", BLOCK),
    ("echo it's fine && git push", "F", ALLOW),
    ("echo it's fine && git push", "M", BLOCK),
    ('echo "unterminated && git push', "F", ALLOW),
    ("cat <<EOF\nnever closed\ngit rebase", "F", ALLOW),
    ('echo "unterminated\ngit push origin feature-x', "F", ALLOW),
    ("echo 'unterminated; git status", "F", ALLOW),
    # Gaps of the hook from before T-2625 that Tier B keeps, because it is
    # that hook: it does not split on `&` or newlines and does not strip
    # comments. The previous head of this PR blocked these.
    ("git push origin HEAD:main & git status", "F", ALLOW),
    ("git push origin main # comment", "F", ALLOW),
    ("git push \\\n  origin main", "F", ALLOW),
    ('echo "unterminated\ngit push origin main', "F", ALLOW),
    ("git commit -m x # c ' q\ngit push", "M", ALLOW),
    ("cat <<EOF > f\nbody\nEOF\ngit push", "M", ALLOW),
    # It also reads the branch before the command runs, so a branch switch
    # earlier in the same command is not seen. Tier A closes this after a
    # `cd` only.
    ("git checkout main && git push", "F", ALLOW),
    ("git checkout main; git push", "F", ALLOW),
    # The same gaps with a `cd` word present: the directory is unknown, but
    # the old checks do not see the git operation at all (a push on a later
    # line; `-c 'git` read as a git option).
    ("# it's a comment about cd\ngit push", "F", ALLOW),
    ("# it's a comment about cd\ngit push", "M", ALLOW),
    ("cat > /dev/null <<EOF\ncd {M} and it's\nEOF\ngit push", "F", ALLOW),
    ("cat > /dev/null <<-'EOF'\n\tcd {M}\n\tEOF\ngit push", "F", ALLOW),
    ("cd {F} && bash -c 'git rebase x'", "M", ALLOW),
    ("cd ../feat-repo && bash -c 'git rebase x'", "M", ALLOW),
    ("bash -c 'git rebase x'", "M", ALLOW),
]


def _fill(template: str, paths: dict[str, str]) -> str:
    for key, path in paths.items():
        template = template.replace("{" + key + "}", path)
    return template


def _memoized(real):
    """Cache branch detection per (session, cwd): the repos do not change."""
    cache = {}

    def get_current_branch(cwd=None):
        key = (os.getcwd(), cwd)
        if key not in cache:
            cache[key] = real(cwd)
        return cache[key]

    return get_current_branch


def run_dir_cases(paths: dict[str, str]) -> list[str]:
    failures = []
    for template, session, expect_block in DIR_CASES:
        os.chdir(paths[session])
        blocked = hook.check_command(_fill(template, paths)) is not None
        if blocked != expect_block:
            failures.append(
                f"  {template!r} from session {session}: expected "
                f"{'BLOCK' if expect_block else 'ALLOW'}, got "
                f"{'BLOCK' if blocked else 'ALLOW'}"
            )
    return failures


# Fragments for the differential test: every prefix, joined every way, with
# every git operation.
# The differential test's own list of git subcommands that cannot switch
# branches, kept apart from the hook's so that a mistake there shows up here.
_SAME_BRANCH = {"add", "commit", "status", "diff", "log", "show", "fetch", "pull", "merge", "push", "rebase", "stash"}


def _subcommand(text: str) -> str:
    words = text.split() + ["", "", ""]
    return words[3] if words[1] == "-C" else words[1]


def _may_drop_block(steps) -> bool:
    """True if a plain chain is one where the new hook may allow what the old one blocks.

    That takes a chain of only `cd` and `git` commands that has left the
    session directory, in which no command the old hook blocks comes after a
    git command that can switch branches.
    """
    if steps is None or any(text.split()[0] != "git" for text, _, _ in steps):
        return False
    for i, (text, _, _) in enumerate(steps):
        earlier_keep_branch = all(_subcommand(t) in _SAME_BRANCH for t, _, _ in steps[:i])
        if old_hook.check_command(text) and not earlier_keep_branch:
            return False
    return any(directory not in (None, hook.UNKNOWN_DIR) for _, directory, _ in steps)


_PREFIXES = [
    "", "true", "cd {F}", "cd {M}", "cd ../feat-repo", "cd ../main-repo", "cd '{F}'",
    "cd feat-repo", "cd $DIR", "cd -", "cd {F} extra", "pushd {F}", "(cd {F})",
    "builtin cd {F}", "X=1 cd {F}", "GIT_DIR={M}/.git", "echo 'cd {F}'", "echo \\$'a\\'",
    "cd {F} && cd {M}", "cd {M} && cd {F}", "cd {F} && nice", "cd {F} && true &&", "true && cd {F} &&",
    # an earlier git command that can, or cannot, switch branches
    "cd {F} && git checkout main", "cd {F} && git switch main", "cd {F} && git checkout -B main",
    "cd {F} && git branch -m main", "cd {F} && git symbolic-ref HEAD refs/heads/main",
    "cd {F} && git -C {F} checkout main", "cd {F} && git --no-pager log", "cd {F} && git reset --hard x",
    "cd {F} && git rebase x main", "cd {F} && git stash branch main", "git checkout main && cd {F}",
    "cd {F} && git fetch", "cd {F} && git stash", "cd {F} && git rebase x", "cd {F} && git add . && git commit -m x",
    "cd {M} && git checkout feature-x", "git checkout main",
    # tracked directories where branch detection is not the plain case
    "cd {A}", "cd {U}", "cd {D}", "cd {A} && git fetch",
]
_JOINS = [" && ", "&&", "; ", " || ", " & ", " | ", "\n", " "]
_OPERATIONS = [
    "git push", "git push origin HEAD", "git push origin main", "git push origin feature-x",
    "git rebase x", "git reset --hard", "git commit --amend", "git restore .", "git clean -fd",
    "git status", "git -C {F} rebase x", "git -C {M} rebase x", "git -C ../main-repo rebase x",
    "git --git-dir={M}/.git rebase x", "git commit -m 'cd' && git push", "git rebase x &",
]


def run_differential(paths: dict[str, str]) -> tuple[list[str], int]:
    """Whatever the old hook blocks, the new one blocks too.

    The one exception is a plain chain of only `cd` and git commands that
    cannot switch branches, once it has left the session directory: there the
    new hook knows where git runs and the old one did not (_may_drop_block).
    """
    corpus = {cmd for cmd, _, _ in CASES} | {t for t, _, _ in DIR_CASES}
    corpus |= {p + j + o for p, j, o in itertools.product(_PREFIXES, _JOINS, _OPERATIONS)}
    failures, checked = [], 0
    for template in sorted(corpus):
        cmd = _fill(template, paths)
        for session in ("M", "F"):
            os.chdir(paths[session])
            checked += 1
            if not old_hook.check_command(cmd) or hook.check_command(cmd):
                continue
            if not _may_drop_block(hook.plain_chain(cmd)):
                failures.append(f"  old blocks, new allows: {template!r} from session {session}")
    return failures, checked


def run_grammar_cases() -> tuple[list[str], int]:
    """Pin what is a plain chain (Tier A), without any repository.

    The differential test trusts the hook's own Tier A verdict, so the grammar
    gets its own check: anything the shell could expand or split on must make
    the command not plain.
    """
    not_plain = ["", " ", "&&", "git status &&", "&& git status", "git status && && git push"]
    for ch in ";|&<>(){}$`\\#!*?[]^\n\r\x00'\"":
        not_plain += [f"git status {ch} git push", f"git status{ch}", f"{ch}git status", f"git log a{ch}b"]
    for ch in "$`\\":
        not_plain.append(f'git commit -m "a{ch}b"')
    not_plain += [f"{word} x && git status" for word in sorted(hook._NOT_PLAIN)]
    not_plain += [
        "A=1 git status", "A=1", "'git' status", "\"git\" status", "git status 'a''b'", "git 'a'b status",
        "git commit -m \"a\"\"b\"", "git status\n", "git status &&\ngit push",
        "cd", "cd /tmp /tmp", "cd -", "cd -P /tmp", "cd tmp", "cd ~root", "cd ~+", "cd =ls", "cd /nonexistent-dir-x",
        "cd /tmp~x", "cd '~'", "cd ''", "cd /tmp && cd",
        "GIT_DIR=/x git status", "git --git-dir=/x status", "git --work-tree /x status", "echo GIT_WORK_TREE",
        "git -C", "git -C '/tmp' status", "git -C ~/x status", "git -C /tmp -C x status", "git -c a=b -C /tmp status",
        "git commit --amend -C HEAD", "git commit -m 'use -C here'", "git -C/tmp status",
    ]
    plain = [
        "git status", " git status ", "git status&&git push", "git\tstatus  &&  git push",
        "git commit -m 'a;b|c&d(e)#f$g`h\\i' && git push", 'git commit -m "a;b|c&d(e)#f\'g" && git push',
        "git commit -m 'line one\n\nline two' && git push", "cd / && git status", "cd /usr/ && cd .. && cd ./usr",
        "git -C /tmp status", "git -C sub/dir push origin x", "echo cd pushd popd && make VAR=1 test",
    ]
    failures = [f"  should not be a plain chain: {cmd!r}" for cmd in not_plain if hook.plain_chain(cmd) is not None]
    failures += [f"  should be a plain chain: {cmd!r}" for cmd in plain if hook.plain_chain(cmd) is None]
    return failures, len(not_plain) + len(plain)


def run_branch_detection_cases(paths: dict[str, str]) -> list[str]:
    """What get_current_branch reports in each repository state.

    Whatever the old hook's detection counts as protected must still count.
    """
    expected = {
        "M": "main", "F": "feature-x", "SUB": "feature-x", "P": None,
        "A": "main",          # the old detection says `heads/main`
        "U": "main",          # the old detection fails and says None
        "D": "HEAD",          # detached: unchanged
        "BARE": "main", "LITERAL": "heads/main",
    }
    failures = []
    for key, branch in expected.items():
        got = REAL_GET_CURRENT_BRANCH(paths[key])
        if got != branch:
            failures.append(f"  branch detection in {key}: expected {branch!r}, got {got!r}")
        if REAL_OLD_GET_CURRENT_BRANCH(paths[key]) in hook.PROTECTED and got not in hook.PROTECTED:
            failures.append(f"  branch detection in {key}: protected before, {got!r} now")
    return failures


def run_error_cases(paths: dict[str, str]) -> list[str]:
    """An exception in the new logic gives the Tier B "unknown directory" outcome.

    Runs outside any repo, so only the unknown directory can make a command block.
    """
    failures = []
    os.chdir(paths["P"])

    def expect(label: str, cmd: str, expect_block: bool):
        if (hook.check_command(cmd) is not None) != expect_block:
            failures.append(f"  {label}: expected {cmd!r} to {'BLOCK' if expect_block else 'ALLOW'}")

    real_plain_chain = hook.plain_chain

    def broken(command):
        raise RuntimeError("bug")

    hook.plain_chain = broken
    try:
        expect("broken plain_chain", "git rebase", BLOCK)
        expect("broken plain_chain", "git push", BLOCK)
        expect("broken plain_chain", "git status", ALLOW)
        expect("broken plain_chain", "git push origin feature-x", ALLOW)
        expect("broken plain_chain", "ls", ALLOW)
    finally:
        hook.plain_chain = real_plain_chain

    # The same when the failure is in checking the steps of a plain chain.
    real_check_steps = hook.check_steps
    hook.check_steps = broken
    try:
        expect("broken check_steps", "git rebase", BLOCK)
        expect("broken check_steps", f"cd {paths['F']} && git rebase", BLOCK)
        expect("broken check_steps", f"cd {paths['F']} && git status", ALLOW)
    finally:
        hook.check_steps = real_check_steps

    reason = hook.check_command("cd $DIR && git rebase") or ""
    if "git -C <path>" not in reason:
        failures.append(f"  unknown directory: the reason should carry the hint, got {reason!r}")

    # `cd ~` without HOME raises KeyError inside cd_target.
    home = os.environ.pop("HOME")
    try:
        expect("no HOME", "cd ~ && git rebase", BLOCK)
        expect("no HOME", "cd ~ && git status", ALLOW)
    finally:
        os.environ["HOME"] = home
    return failures


def run_message_cases(paths: dict[str, str]) -> list[str]:
    """A block that rests on a directory the hook is not sure of says so."""
    hint = ("git -C <path>", "cd /abs/path && git")
    # (session, command, text the reason must contain, text it must not contain)
    cases = [
        # unknown directory, from a feature session: no claim about main
        ("F", "cd sub && git push", hint, ("on main",)),
        ("F", "cd {M}; git rebase x", hint, ("on main",)),
        # the session is on main, but the command may not run there
        ("M", "cd {F} && npm test && git push", hint, ("on main",)),
        ("M", "cd {F} && git status | head && git rebase origin/main", hint, ("on main",)),
        ("M", "cd {F}; git rebase x", hint, ("on main",)),
        # a branch switch earlier in the chain
        ("M", "cd {F} && git checkout main && git push", hint, ("on main",)),
        # facts stay facts, without the hint
        ("F", "cd {M} && git rebase x", ("git rebase while on main",), hint),
        ("M", "git rebase x", ("git rebase while on main",), hint),
        ("M", "git status | head && git rebase x", ("git rebase while on main",), hint),
        ("F", "cd $DIR && git push origin main", ("Pushing to main",), hint),
    ]
    failures = []
    for session, template, wanted, unwanted in cases:
        os.chdir(paths[session])
        reason = hook.check_command(_fill(template, paths)) or ""
        if not all(w in reason for w in wanted) or any(u in reason for u in unwanted):
            failures.append(f"  message for {template!r} from session {session}: {reason!r}")
    return failures


def run_symlink_cases(paths: dict[str, str]) -> list[str]:
    """`cd ..` is only followed when a logical and a physical shell agree."""
    failures = []
    link = paths["M"] + "/link"  # -> {F}/sub

    def expect(label: str, cmd: str, expect_block: bool):
        if (hook.check_command(cmd) is not None) != expect_block:
            failures.append(f"  {label}: expected {cmd!r} to {'BLOCK' if expect_block else 'ALLOW'}")

    # In the chain: after `cd {M}/link`, `cd ..` is {M} by name and {F} through
    # the symlink.
    os.chdir(paths["F"])
    expect("symlink in chain", f"cd {link} && git rebase x", ALLOW)
    expect("symlink in chain", f"cd {link} && cd .. && git rebase x", BLOCK)
    expect("symlink in chain", f"cd {link}/.. && git rebase x", BLOCK)

    # At the start: the session is {F}/sub, but $PWD reaches it as {M}/link, so
    # a shell that inherits $PWD takes `cd ..` to {M}.
    os.chdir(paths["SUB"])
    old_pwd = os.environ.get("PWD")
    try:
        os.environ["PWD"] = paths["SUB"]
        expect("PWD is the real path", "cd .. && git rebase x", ALLOW)
        os.environ["PWD"] = "/somewhere/stale"
        expect("PWD is stale", "cd .. && git rebase x", ALLOW)
        os.environ["PWD"] = link
        expect("PWD is a symlink", "cd .. && git rebase x", BLOCK)
        expect("PWD is a symlink", f"cd {paths['F']} && git rebase x", ALLOW)
    finally:
        if old_pwd is None:
            del os.environ["PWD"]
        else:
            os.environ["PWD"] = old_pwd
    return failures


def run_repo_cases() -> tuple[list[str], int]:
    """Build the throwaway repos and run everything that needs them."""
    old_cwd, old_home = os.getcwd(), os.environ.get("HOME")
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }
    hook.get_current_branch = _memoized(REAL_GET_CURRENT_BRANCH)
    old_hook.get_current_branch = _memoized(old_hook.get_current_branch)
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        paths = {
            "M": f"{root}/main-repo", "F": f"{root}/feat-repo", "S": f"{root}/feat repo", "P": root,
            "A": f"{root}/tag-repo", "U": f"{root}/new-repo", "D": f"{root}/detached-repo",
            "LITERAL": f"{root}/literal-repo", "BARE": f"{root}/bare.git",
        }
        repos = [(paths[key], "feature-x" if key in "FS" else "main") for key in ("M", "F", "S", "A", "D", "LITERAL")]
        for path, branch in repos:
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
        for path, args in (
            (paths["A"], ["tag", "main"]),
            (paths["D"], ["checkout", "-q", "--detach"]),
            # a branch that is literally named heads/main, next to main
            (paths["LITERAL"], ["branch", "heads/main"]),
            (paths["LITERAL"], ["symbolic-ref", "HEAD", "refs/heads/heads/main"]),
            (root, ["init", "-q", paths["U"]]),
            (paths["U"], ["symbolic-ref", "HEAD", "refs/heads/main"]),
            (root, ["clone", "-q", "--bare", paths["M"], paths["BARE"]]),
        ):
            subprocess.run(["git", "-C", path, *args], check=True, env=git_env)
        paths["SUB"] = paths["F"] + "/sub"
        os.mkdir(paths["SUB"])
        os.symlink(paths["SUB"], paths["M"] + "/link")
        os.environ["HOME"] = paths["M"]
        os.environ.pop("PWD", None)
        try:
            failures = run_branch_detection_cases(paths)
            failures += run_dir_cases(paths)
            differential_failures, checked = run_differential(paths)
            failures += differential_failures
            failures += run_error_cases(paths)
            failures += run_message_cases(paths)
            failures += run_symlink_cases(paths)
        finally:
            os.chdir(old_cwd)
            os.environ["PWD"] = old_cwd
            if old_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old_home
    return failures, checked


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

    grammar_failures, grammar = run_grammar_cases()
    repo_failures, differential = run_repo_cases()
    failures += grammar_failures + repo_failures
    summary = (
        f"{len(CASES)} pinned-branch cases, {grammar} grammar cases, {len(DIR_CASES)} directory cases, "
        f"{differential} differential checks against the hook from before T-2625, "
        f"9 branch-detection, 11 error-path, 10 message and 7 symlink checks"
    )

    if failures:
        print(f"FAILED {len(failures)} of: {summary}")
        print("\n".join(failures))
        return 1
    print(f"ok: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
