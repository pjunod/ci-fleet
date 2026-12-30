"""Object-only Git and a credential-free, pinned-policy paperwork verifier.

The publisher is the only process that receives a write token. PR files are
materialized as data, never checked out through Git filters. A verifier runs
installed policy in a new network/PID namespace with no host home or /etc.
Missing bubblewrap is a refusal, never permission to execute PR code locally.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.parse

SHA = re.compile(r"[0-9a-f]{40}\Z")
OVERLAY_DIRS = ("scripts", "validation", "tests")
OVERLAY_FILES = (".gitignore", ".ignore")
RELEASE_FILES = frozenset({"clients/apple/project.yml", "clients/android/app/build.gradle.kts",
                           "docs/STATUS.html"})
MAX_FILES = 100_000
MAX_BLOB = 64 * 1024 * 1024
MAX_CHANGE = 8 * 1024 * 1024


# -I protects Python startup, but the approved fixer intentionally adds its
# data root to sys.path. Install this boundary *before* it runs: root data such
# as dataclasses.py must never become executable policy. The selected policy
# uses stdlib and ordinary imports from only these three replaced directories.
VERIFIER_BOOTSTRAP = r'''
import importlib.machinery as _machinery
import os as _os
import runpy as _runpy
import sys as _sys

_script = _os.path.realpath(_sys.argv[1])
_root = _os.path.dirname(_os.path.dirname(_script))
if _script != _root + "/scripts/paperwork-fix":
    raise ImportError("not the pinned paperwork entrypoint")
_policy = tuple(_root + "/" + part for part in ("scripts", "validation", "tests"))
_runtime = tuple(_os.path.realpath(path) for path in
                 (_sys.prefix, _sys.base_prefix, _sys.exec_prefix, "/usr", "/bin", "/lib", "/lib64")
                 if path and _os.path.realpath(path) not in ("/", _root))

def _under(path, roots):
    return any(path == root or path.startswith(root + "/") for root in roots)

def _approve(origin):
    if origin in ("built-in", "frozen"):
        return
    if not isinstance(origin, str):
        raise ImportError("unapproved paperwork import without a source identity")
    path = _os.path.realpath(origin)
    # Data-root denial takes precedence even if someone installs a virtualenv
    # beneath it. Only policy directories replaced from the approved SHA count.
    if _under(path, (_root,)):
        allowed = _under(path, _policy)
    else:
        allowed = _under(path, _runtime)
    if not allowed:
        raise ImportError("unapproved paperwork import: " + origin)

class _PolicyImports:
    def find_spec(self, fullname, path=None, target=None):
        spec = _machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None:
            return None
        if spec.origin is not None:
            _approve(spec.origin)
        locations = spec.submodule_search_locations
        if locations is not None:
            for location in locations:
                _approve(location)
        if spec.origin is None and locations is None:
            raise ImportError("unapproved paperwork import without a source identity")
        return spec

# No unguarded custom meta finder can supply a loader after our denial. These
# built-in/frozen loaders execute interpreter code, never repository files.
_sys.meta_path[:] = [_PolicyImports(), _machinery.BuiltinImporter, _machinery.FrozenImporter]
_sys.argv = _sys.argv[1:]
_runpy.run_path(_script, run_name="__main__")
'''


class GitError(RuntimeError):
    """A refusal or an uncertain Git operation; do not retry a push blindly."""


def exact_sha(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise GitError("expected an exact lowercase SHA-1")
    return value


def safe_path(value: str) -> str:
    path = PurePosixPath(value)
    if (not value or not value.isascii() or value != path.as_posix() or path.is_absolute()
            or any(part in ("", ".", "..") or part.casefold().rstrip(" .") == ".git"
                   or part.endswith((" ", ".")) for part in path.parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or path.parts[0].startswith(".publisher-")
            or "\\" in value or len(value.encode()) > 4096):
        raise GitError("unsafe tree path")
    return value


def overlay(path: str) -> bool:
    return path in OVERLAY_FILES or any(path == root or path.startswith(root + "/") for root in OVERLAY_DIRS)


def environment() -> dict[str, str]:
    """Do not inherit credentials, Python hooks, SSH agents, or Git config."""
    return {"PATH": "/usr/bin:/bin:/usr/local/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_ATTR_NOSYSTEM": "1"}


def config_args() -> list[str]:
    return ["-c", "core.hooksPath=" + os.devnull, "-c", "core.attributesFile=" + os.devnull,
            "-c", "credential.helper=", "-c", "commit.gpgsign=false",
            "-c", "http.followRedirects=false", "-c", "protocol.allow=never",
            "-c", "protocol.http.allow=always", "-c", "protocol.https.allow=always",
            "-c", "protocol.file.allow=never"]


class Git:
    def __init__(self, repo_dir, remote_url: str, token: str, policy_sha: str, work_root,
                 *, max_bytes: int = 512 * 1024 * 1024):
        parsed = urllib.parse.urlsplit(remote_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise GitError("remote must be an operator-configured HTTP(S) URL without credentials")
        self.repo = Path(repo_dir)
        self.remote = remote_url
        self.token = token
        self.policy_sha = exact_sha(policy_sha)
        self.work_root = Path(work_root)
        self.max_bytes = max_bytes
        if self.repo.is_symlink() or self.work_root.is_symlink():
            raise GitError("publisher state paths must not be symlinks")
        self.repo.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.work_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not (self.repo / "HEAD").is_file():
            self._run(["init", "--bare", "--quiet", str(self.repo)], outside=True)
        if self._run(["rev-parse", "--is-bare-repository"]).strip() != b"true":
            raise GitError("publisher object store must be bare")

    def _run(self, args, *, data=None, remote=False, outside=False, cwd=None, extra_env=None):
        env = environment()
        if extra_env:
            env.update(extra_env)
        if remote:
            auth = base64.b64encode(("x-access-token:" + self.token).encode()).decode()
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                       GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
        cmd = ["git", *config_args()]
        if not outside:
            cmd += ["--git-dir", str(self.repo)]
        cmd += list(args)
        try:
            result = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=cwd, env=env, timeout=180, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError("Git operation failed or outcome is uncertain") from exc
        if result.returncode:
            # Git HTTP diagnostics can include a configured header. Never surface
            # subprocess output from an authenticated call, including on errors.
            raise GitError("authenticated Git operation failed or outcome is uncertain" if remote
                           else "local Git operation refused")
        return result.stdout

    def fetch(self, *refs):
        if len(refs) == 1 and isinstance(refs[0], (list, tuple)):
            refs = tuple(refs[0])
        if not refs:
            raise GitError("fetch needs an exact object or branch")
        for ref in refs:
            if not isinstance(ref, str) or not (SHA.fullmatch(ref) or ref.startswith("refs/heads/")):
                raise GitError("fetch accepts exact SHAs or full work refs")
            if not SHA.fullmatch(ref):
                branch = ref.removeprefix("refs/heads/")
                if not branch or branch.startswith(("-", "refs/")):
                    raise GitError("invalid fetch branch")
                self._run(["check-ref-format", "--branch", branch])
        self._run(["fetch", "--no-tags", "--no-recurse-submodules", "--", self.remote, *refs], remote=True)

    def tree(self, revision: str) -> dict[str, tuple[str, str]]:
        exact_sha(revision)
        result = {}
        folded = set()
        output = self._run(["ls-tree", "-r", "-z", "--full-tree", revision])
        for entry in output.split(b"\0"):
            if not entry:
                continue
            try:
                metadata, raw_path = entry.split(b"\t", 1)
                mode, kind, oid = metadata.decode("ascii").split()
                path = safe_path(raw_path.decode("utf-8"))
            except (ValueError, UnicodeError) as exc:
                raise GitError("unsupported Git tree entry") from exc
            if mode not in ("100644", "100755") or kind != "blob":
                raise GitError("symlinks, submodules, and non-regular files are refused")
            exact_sha(oid)
            if path.casefold() in folded:
                raise GitError("case-colliding tree paths are refused")
            # File/directory conflicts are impossible in a Git tree, but a
            # case-folded ancestor can collide on the external Mac filesystem.
            folded.add(path.casefold())
            result[path] = (mode, oid)
            if len(result) > MAX_FILES:
                raise GitError("tree file count exceeds publisher bound")
        file_names = set(folded)
        spellings = {}
        for path in result:
            for node in (PurePosixPath(path), *PurePosixPath(path).parents):
                spelling = node.as_posix()
                if spelling == ".":
                    continue
                prior = spellings.setdefault(spelling.casefold(), spelling)
                if prior != spelling:
                    raise GitError("case-colliding directory spellings are refused")
            if any(parent.as_posix().casefold() in file_names for parent in PurePosixPath(path).parents
                   if parent.as_posix() != "."):
                raise GitError("case-colliding tree file/directory paths are refused")
        return result

    def _blobs(self, entries) -> dict[str, bytes]:
        objects = sorted({oid for _, oid in entries.values()})
        if not objects:
            return {}
        request = ("\n".join(objects) + "\n").encode()
        sizes = self._run(["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"], data=request)
        lengths = {}
        for line in sizes.splitlines():
            fields = line.split()
            if len(fields) != 3 or fields[1] != b"blob":
                raise GitError("object is not a regular blob")
            size = int(fields[2])
            if size > MAX_BLOB:
                raise GitError("blob exceeds publisher size bound")
            lengths[fields[0].decode()] = size
        if len(lengths) != len(objects):
            raise GitError("incomplete blob size listing")
        total = sum(lengths[oid] for _, oid in entries.values())
        if total > self.max_bytes:
            raise GitError("tree exceeds publisher size bound")
        raw = self._run(["cat-file", "--batch"], data=request)
        cursor = 0
        blobs = {}
        for oid in objects:
            end = raw.find(b"\n", cursor)
            if end < 0:
                raise GitError("truncated blob stream")
            header = raw[cursor:end].split()
            if len(header) != 3 or header[0].decode() != oid or header[1] != b"blob":
                raise GitError("wrong blob stream identity")
            size = int(header[2]); cursor = end + 1
            body = raw[cursor:cursor + size]
            if len(body) != size or raw[cursor + size:cursor + size + 1] != b"\n":
                raise GitError("truncated blob stream")
            blobs[oid] = body
            cursor += size + 1
        return blobs

    @staticmethod
    def _materialize(root: Path, entries, blobs):
        for path, (mode, oid) in entries.items():
            destination = root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(blobs[oid])
            destination.chmod(0o755 if mode == "100755" else 0o644)

    @staticmethod
    def check_sandbox():
        """Read-only startup probe; do not claim isolation from an installed name."""
        executable = shutil.which("bwrap", path=environment()["PATH"])
        if not executable:
            raise GitError("bubblewrap is required; refusing unsandboxed verification")
        command = [executable, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
        for system in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(system).exists():
                command += ["--ro-bind", system, system]
        command += ["--proc", "/proc", "--dev", "/dev", "--clearenv", "--", "/usr/bin/true"]
        try:
            result = subprocess.run(command, env=environment(), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError("bubblewrap isolation probe did not complete") from exc
        if result.returncode:
            raise GitError("bubblewrap cannot establish the required isolation")

    def _sandbox_command(self, workspace: Path, base: str, target: str) -> list[str]:
        executable = shutil.which("bwrap", path=environment()["PATH"])
        if not executable:
            raise GitError("bubblewrap is required; refusing unsandboxed verification")
        command = [executable, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
        for system in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(system).exists():
                command += ["--ro-bind", system, system]
        command += ["--proc", "/proc", "--dev", "/dev", "--bind", str(workspace), "/work",
                    "--chdir", "/work", "--clearenv"]
        for key, value in dict(environment(), TMPDIR="/work/.publisher-tmp", PYTHONDONTWRITEBYTECODE="1",
                               PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1").items():
            command += ["--setenv", key, value]
        command += ["--", "/usr/bin/env", "python3", "-I", "-B", "-c", VERIFIER_BOOTSTRAP,
                    "/work/scripts/paperwork-fix", "--base", base, "--merge-target", target]
        return command

    def plan(self, head: str, base: str, target: str) -> dict[str, bytes]:
        """Compute canonical edits without a credential in the verifier process."""
        for revision in (head, base, target):
            exact_sha(revision)
        original = self.tree(head)
        policy = {path: value for path, value in self.tree(self.policy_sha).items() if overlay(path)}
        if "scripts/paperwork-fix" not in policy:
            raise GitError("approved policy has no paperwork-fix entrypoint")
        original_blobs = self._blobs(original)
        policy_blobs = self._blobs(policy)
        effective_size = (sum(len(original_blobs[oid]) for path, (_, oid) in original.items() if not overlay(path))
                          + sum(len(policy_blobs[oid]) for _, oid in policy.values()))
        if effective_size > self.max_bytes:
            raise GitError("overlaid tree exceeds publisher size bound")
        with tempfile.TemporaryDirectory(prefix="verify-", dir=self.work_root) as name:
            work = Path(name)
            self._run(["init", "--quiet", str(work)], outside=True)
            self._run(["-C", str(work), "-c", "protocol.file.allow=always", "fetch", "--no-tags", "--no-recurse-submodules", str(self.repo),
                       head, base, target], outside=True)
            self._run(["-C", str(work), "update-ref", "refs/heads/verify", head], outside=True)
            self._run(["-C", str(work), "symbolic-ref", "HEAD", "refs/heads/verify"], outside=True)
            self._run(["-C", str(work), "read-tree", head], outside=True)
            self._materialize(work, original, original_blobs)
            for path in OVERLAY_DIRS + OVERLAY_FILES:
                destination = work / path
                if destination.is_dir():
                    shutil.rmtree(destination)
                elif destination.exists():
                    destination.unlink()
            self._materialize(work, policy, policy_blobs)
            (work / ".publisher-tmp").mkdir()
            command = self._sandbox_command(work, base, target)
            log_path = self.work_root / (work.name + ".log")
            with log_path.open("xb") as log:
                try:
                    completed = subprocess.run(command, env=environment(), stdin=subprocess.DEVNULL,
                                               stdout=log, stderr=subprocess.STDOUT, timeout=300, check=False)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise GitError("isolated policy verifier did not finish") from exc
            if completed.returncode:
                raise GitError("isolated approved policy refused this tree; see verifier log")
            # The policy is code, not a proposed PR edit. Restore it before
            # checking the output and never allow a policy-directory edit out.
            for path in OVERLAY_DIRS + OVERLAY_FILES:
                destination = work / path
                if destination.is_symlink():
                    raise GitError("policy output created a symlink")
                if destination.is_dir():
                    shutil.rmtree(destination)
                elif destination.exists():
                    destination.unlink()
            self._materialize(work, {p: e for p, e in original.items() if overlay(p)}, original_blobs)
            actual = set()
            for directory, dirs, files in os.walk(work, followlinks=False):
                relative = Path(directory).relative_to(work)
                if relative == Path("."):
                    dirs[:] = [d for d in dirs if d not in (".git", ".publisher-tmp")]
                for entry in dirs + files:
                    if (Path(directory) / entry).is_symlink():
                        raise GitError("policy output created a symlink")
                for entry in files:
                    actual.add((relative / entry).as_posix())
            if actual != set(original):
                raise GitError("policy added or deleted a tracked file")
            changes = {}
            changed_bytes = 0
            for path, (mode, oid) in original.items():
                item = work / path
                metadata = item.stat()
                executable = bool(metadata.st_mode & stat.S_IXUSR)
                if not stat.S_ISREG(metadata.st_mode) or executable != (mode == "100755"):
                    raise GitError("policy changed a tracked file mode")
                if metadata.st_size > MAX_BLOB:
                    raise GitError("policy output exceeds blob bound")
                value = item.read_bytes()
                old = original_blobs[oid]
                if value == old:
                    continue
                self._allowed_change(path, old, value)
                changes[path] = value
                changed_bytes += len(value)
                if len(changes) > 128 or changed_bytes > MAX_CHANGE:
                    raise GitError("policy output exceeds change bound")
            return changes

    @staticmethod
    def _allowed_change(path: str, old: bytes, new: bytes):
        safe_path(path)
        if overlay(path):
            raise GitError("policy code cannot be published")
        if path.endswith(".md"):
            return
        if (path not in RELEASE_FILES or re.sub(rb"\d+", b"#", old) != re.sub(rb"\d+", b"#", new)):
            raise GitError("policy output is not a supported bookkeeping edit")

    def commit(self, head: str, changes: dict[str, bytes], message: str) -> tuple[str, str]:
        exact_sha(head)
        if not changes or not isinstance(message, str) or not message or "\0" in message:
            raise GitError("empty or invalid fix commit")
        original = self.tree(head)
        blobs = self._blobs({p: original[p] for p in changes if p in original})
        if any(path not in original or not isinstance(value, bytes) for path, value in changes.items()):
            raise GitError("fix changes must edit existing blobs")
        if len(changes) > 128 or sum(map(len, changes.values())) > MAX_CHANGE:
            raise GitError("fix changes exceed publisher bound")
        if all(value == blobs[original[path][1]] for path, value in changes.items()):
            raise GitError("fix commit would not change the tree")
        for path, value in changes.items():
            self._allowed_change(path, blobs[original[path][1]], value)
        with tempfile.TemporaryDirectory(prefix="index-", dir=self.work_root) as name:
            env = {"GIT_INDEX_FILE": str(Path(name) / "index")}
            self._run(["read-tree", head], extra_env=env)
            records = []
            for path, value in sorted(changes.items()):
                oid = self._run(["hash-object", "-w", "--stdin"], data=value).decode().strip()
                records.append(f"{original[path][0]} {exact_sha(oid)}\t{path}\0".encode())
            self._run(["update-index", "-z", "--index-info"], data=b"".join(records), extra_env=env)
            tree = self._run(["write-tree"], extra_env=env).decode().strip()
        stamp = int(self._run(["show", "-s", "--format=%ct", head]).strip()) + 1
        identity = {"GIT_AUTHOR_NAME": "plurx paperwork", "GIT_AUTHOR_EMAIL": "paperwork@noreply.invalid",
                    "GIT_COMMITTER_NAME": "plurx paperwork", "GIT_COMMITTER_EMAIL": "paperwork@noreply.invalid",
                    "GIT_AUTHOR_DATE": f"@{stamp} +0000", "GIT_COMMITTER_DATE": f"@{stamp} +0000"}
        commit = self._run(["commit-tree", exact_sha(tree), "-p", head], data=message.encode(),
                           extra_env=identity).decode().strip()
        return exact_sha(commit), exact_sha(tree)

    def _branch(self, ref: str) -> str:
        if (not isinstance(ref, str) or not ref or ref.startswith(("-", "refs/", "train/"))
                or ref in ("main", "master") or ref.endswith(".lock")):
            raise GitError("not an ordinary work branch")
        self._run(["check-ref-format", "--branch", ref])
        return ref

    def remote_head(self, ref: str) -> str | None:
        self._branch(ref)
        result = self._run(["ls-remote", "--refs", "--", self.remote, "refs/heads/" + ref], remote=True)
        lines = result.decode().splitlines()
        if not lines:
            return None
        if len(lines) != 1:
            raise GitError("ambiguous remote work ref")
        sha, found = lines[0].split("\t")
        if found != "refs/heads/" + ref:
            raise GitError("wrong remote work ref")
        return exact_sha(sha)

    def push(self, commit: str, ref: str, expected: str):
        self._branch(ref)
        exact_sha(commit); exact_sha(expected)
        parents = self._run(["rev-list", "--parents", "-n", "1", commit]).decode().split()
        if parents != [commit, expected]:
            raise GitError("published fix must be one child of the leased head")
        self._run(["push", "--no-verify", "--porcelain",
                   f"--force-with-lease=refs/heads/{ref}:{expected}", "--", self.remote,
                   f"{commit}:refs/heads/{ref}"], remote=True)
