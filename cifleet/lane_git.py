"""Build a batch's tree: a main commit with each member PR head merged in, in order.

A bare repository per watched repo under the collector's state directory.
Merges are computed with `git merge-tree --write-tree` (git 2.38+), so there
is no work tree to clean and a conflict leaves nothing behind. Every member
head stays an ancestor of the batch head (each merge commit's second parent is
the member's exact head), which is what plurx's land checks before it accepts
a batch pass (docs/ci/REQUESTED-LANE.md, "Batches").

The bot token reaches git only through the environment (GIT_CONFIG_* with an
http.extraHeader), never argv or the repository's config.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")


class GitError(RuntimeError):
    pass


class TreeBuilder:
    def __init__(self, root: str | Path, forge_url: str, token: str | None = None, *,
                 author: tuple[str, str] = ("ci-fleet-lane", "ci-fleet-lane@ci-fleet.invalid"), run=subprocess.run,
                 timeout: int = 600):
        self.root = Path(root)
        self.forge_url = forge_url.rstrip("/")
        self.token = token
        self.author = author
        self.run = run
        self.timeout = timeout

    def _dir(self, repo: str) -> Path:
        return self.root / (repo.replace("/", "__") + ".git")

    def _git(self, repo: str, *args: str, auth: bool = True, check: bool = True) -> subprocess.CompletedProcess:
        # auth on every call: the repository is a partial clone, so merge-tree and diff may fetch blobs.
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root), "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
               "GIT_AUTHOR_NAME": self.author[0], "GIT_AUTHOR_EMAIL": self.author[1],
               "GIT_COMMITTER_NAME": self.author[0], "GIT_COMMITTER_EMAIL": self.author[1]}
        if auth and self.token:
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                       GIT_CONFIG_VALUE_0="Authorization: token " + self.token)
        out = self.run(["git", "-C", str(self._dir(repo)), *args], env=env, capture_output=True, text=True,
                       timeout=self.timeout)
        if check and out.returncode != 0:
            raise GitError(f"git {args[0]} failed ({out.returncode}): {(out.stderr or '').strip()[-300:]}")
        return out

    def ensure(self, repo: str) -> None:
        path = self._dir(repo)
        if not (path / "HEAD").exists():
            path.mkdir(parents=True, exist_ok=True)
            self._git(repo, "init", "--bare", "-q")
        # A blobless partial clone: history without file contents; merges fetch only the blobs they touch,
        # which keeps the first fetch small inside the collector's memory budget.
        for key, value in (("remote.origin.url", f"{self.forge_url}/{repo}.git"), ("remote.origin.promisor", "true"),
                           ("remote.origin.partialclonefilter", "blob:none"), ("extensions.partialClone", "origin"),
                           ("gc.auto", "256")):
            self._git(repo, "config", key, value)

    def fetch(self, repo: str, refspecs: list[str]) -> None:
        self._git(repo, "fetch", "-q", "--no-tags", "--filter=blob:none", "origin", *refspecs)

    def rev(self, repo: str, ref: str) -> str | None:
        out = self._git(repo, "rev-parse", "-q", "--verify", ref + "^{commit}", check=False)
        sha = out.stdout.strip()
        return sha if out.returncode == 0 and SHA.fullmatch(sha) else None

    def _merge(self, repo: str, ours: str, theirs: str) -> str | None:
        """The merged tree, or None when the two conflict."""
        out = self._git(repo, "merge-tree", "--write-tree", "--no-messages", ours, theirs, check=False)
        if out.returncode == 1:
            return None
        if out.returncode != 0:
            raise GitError(f"git merge-tree failed ({out.returncode}): {(out.stderr or '').strip()[-300:]}")
        tree = out.stdout.split()[0] if out.stdout.split() else ""
        if not SHA.fullmatch(tree):
            raise GitError("git merge-tree printed no tree")
        return tree

    def _commit(self, repo: str, tree: str, parents: list[str], message: str) -> str:
        args = ["commit-tree", tree]
        for parent in parents:
            args += ["-p", parent]
        sha = self._git(repo, *args, "-m", message).stdout.strip()
        if not SHA.fullmatch(sha):
            raise GitError("git commit-tree printed no commit")
        return sha

    def build(self, repo: str, members: list[tuple[int, str]], label: str, solo_paths=(), base_branch: str = "main") -> dict:
        """Merge each (pr, head) onto the base branch's head, in order.

        Returns {"base", "head", "merged": [pr], "moved": [pr], "solo": [pr], "conflicts": [{"pr", "with"}]}.
        `solo`: the PR changes a path under `solo_paths` (relative to where it forked
        from the base), so it is left out to run alone.
        `moved`: the PR's head is no longer the requested SHA. `with` is the
        earlier member it conflicts with, or None when it does not merge with
        the base itself. `head` is None when nothing merged.
        """
        self.ensure(repo)
        refspecs = [f"+refs/heads/{base_branch}:refs/lane/base"]
        refspecs += [f"+refs/pull/{pr}/head:refs/lane/pr/{pr}" for pr, _ in members]
        self.fetch(repo, refspecs)
        base = self.rev(repo, "refs/lane/base")
        if base is None:
            raise GitError(f"{repo} has no {base_branch}")
        current, merged, moved, conflicts, alone, solo = base, [], [], [], {}, []
        for pr, head in members:
            if self.rev(repo, f"refs/lane/pr/{pr}") != head:
                moved.append(pr)
                continue
            changed = self.changed(repo, base, head) if solo_paths else []
            if solo_paths and (changed is None or any(path.startswith(tuple(solo_paths)) for path in changed)):
                solo.append(pr)
                continue
            tree = self._merge(repo, current, head)
            if tree is None:
                conflicts.append({"pr": pr, "with": self._culprit(repo, base, head, merged, alone)})
                continue
            current = self._commit(repo, tree, [current, head], f"lane {label}: merge #{pr} at {head}")
            merged.append((pr, head))
        for pr, _ in members:  # the frozen heads live on in the batch commits; keep no per-PR refs
            self._git(repo, "update-ref", "-d", f"refs/lane/pr/{pr}", check=False)
        return {"base": base, "head": current if merged else None, "merged": [pr for pr, _ in merged],
                "moved": moved, "solo": solo, "conflicts": conflicts}

    def changed(self, repo: str, base: str, head: str) -> list[str] | None:
        """Paths the head changed since it forked from the base; None when that cannot be told (then: solo)."""
        fork = self._git(repo, "merge-base", base, head, check=False).stdout.strip()
        if not SHA.fullmatch(fork):
            return None
        out = self._git(repo, "diff", "-z", "--name-only", "--no-renames", fork, head, check=False)
        if out.returncode != 0:
            return None
        return [path for path in out.stdout.split("\0") if path]

    def _culprit(self, repo: str, base: str, head: str, merged: list, alone: dict) -> int | None:
        if self._merge(repo, base, head) is None:
            return None  # it does not merge with the base itself
        for pr, other in merged:
            if pr not in alone:
                tree = self._merge(repo, base, other)
                alone[pr] = self._commit(repo, tree, [base, other], f"probe #{pr}") if tree else None
            if alone[pr] and self._merge(repo, alone[pr], head) is None:
                return pr
        return merged[-1][0] if merged else None

    def push(self, repo: str, sha: str, branch: str) -> None:
        if not SHA.fullmatch(sha) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", branch):
            raise GitError("refusing to push an unexpected ref")
        self._git(repo, "push", "-q", "--force", "origin", f"{sha}:refs/heads/{branch}")
