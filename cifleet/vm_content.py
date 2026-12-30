"""Trust a Firecracker attempt by the reviewed bytes it runs, not by one commit.

A content policy maps repository paths to the SHA-256 of their exact bytes.
The map is reviewed controller configuration, never read from the
repository it verifies. Each candidate run is checked at its own immutable
commit before any reservation; the verdict for a (commit, content map) pair
never changes, so it is cached in the controller ledger.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import urllib.parse

from . import ledger_connection
from .forgejo import ForgejoError

MAX_PATHS = 16
MAX_FILE_BYTES = 256 * 1024
MAX_DETAIL_PATHS = 16
# The collector accepts refusal details of 1 to 300 characters; a longer
# detail would make every exchange fail, so each one is bounded here.
MAX_DETAIL_CHARS = 300
STALE_SECONDS = 4 * 3600
CONTENT_STATUSES = ("content_changed", "content_stale")
# A leading dot allows .github/.forgejo; ".." segments are refused separately.
PATH = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./ +@-]{0,255}")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
WORKFLOW_DIRS = (".github/workflows/", ".forgejo/workflows/")
# Repository paths a workflow can execute or source outside its own text.
LOCAL_USES = re.compile(r"""uses:\s*['"]?\./([^\s'"#]+)""")
LOCAL_SCRIPT = re.compile(
    r"""(?<![\w/.-])(?:\./)?((?:scripts|tools|bin|ci|deploy|\.github|\.forgejo)/[\w./-]+)""")
MAKE = re.compile(r"(?:^|[\s;&|(])make(?:\s|$)", re.M)


def normalize_content(value, workflow: str) -> tuple[tuple[str, str], ...]:
    """Validate a reviewed content map and return it in canonical order."""
    if not isinstance(value, dict) or not 1 <= len(value) <= MAX_PATHS:
        raise ValueError(f"a content policy needs 1 to {MAX_PATHS} reviewed paths")
    for path, digest in value.items():
        if (not isinstance(path, str) or not PATH.fullmatch(path) or ".." in path.split("/")
                or path.endswith("/") or "//" in path):
            raise ValueError("content paths must be plain repository-relative files")
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError("content digests must be lowercase SHA-256 values")
    if not any(path in value for path in (base + workflow for base in WORKFLOW_DIRS)):
        raise ValueError("the content set must include the reviewed workflow file itself")
    return tuple(sorted(value.items()))


def content_hash(content: tuple[tuple[str, str], ...]) -> str:
    return sha256(json.dumps(content, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class ContentVerdict:
    trusted: bool
    paths: tuple[str, ...]
    first_seen: int
    cached: bool = False
    unavailable: bool = False


def local_references(workflow_text: str) -> set[str]:
    """Repository paths the workflow could run beyond its own text."""
    found = {match.rstrip("/") for match in LOCAL_USES.findall(workflow_text)}
    found.update(match.rstrip(".,;:)'\"") for match in LOCAL_SCRIPT.findall(workflow_text))
    if MAKE.search(workflow_text):
        found.add("Makefile")
    return found


def bounded(detail: str) -> str:
    return detail if len(detail) <= MAX_DETAIL_CHARS else detail[:MAX_DETAIL_CHARS - 1] + "…"


def _uncovered(references: set[str], paths: set[str]) -> list[str]:
    missing = []
    for reference in sorted(references):
        # A local action directory is covered only by reviewed files inside it.
        if reference in paths or any(path.startswith(reference + "/") for path in paths):
            continue
        missing.append("local reference: " + reference)
    return missing


def _workflow_path(content) -> str:
    return next(path for path, _ in content if path.startswith(WORKFLOW_DIRS))


class ContentCache:
    """Durable verdicts in the controller ledger, keyed by commit and content map."""

    def __init__(self, ledger_path):
        self.path = ledger_path

    def _connect(self):
        db = ledger_connection.connect(self.path)
        db.execute("""
            CREATE TABLE IF NOT EXISTS vm_content_checks (
                commit_sha TEXT NOT NULL, content_hash TEXT NOT NULL,
                trusted INTEGER NOT NULL, paths TEXT NOT NULL, first_seen INTEGER NOT NULL,
                PRIMARY KEY (commit_sha, content_hash)
            )
        """)
        return db

    def get(self, commit: str, digest: str):
        with closing(self._connect()) as db:
            row = db.execute("SELECT trusted, paths, first_seen FROM vm_content_checks "
                             "WHERE commit_sha = ? AND content_hash = ?", (commit, digest)).fetchone()
        return None if row is None else ContentVerdict(bool(row[0]), tuple(json.loads(row[1])), row[2], True)

    def put(self, commit: str, digest: str, verdict: ContentVerdict) -> ContentVerdict:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO vm_content_checks VALUES (?,?,?,?,?)",
                       (commit, digest, int(verdict.trusted), json.dumps(list(verdict.paths)), verdict.first_seen))
        return self.get(commit, digest)


def check_content(forge, repo: str, commit: str, content, cache: ContentCache | None, *, now: int) -> ContentVerdict:
    """Compare every reviewed path at the run's exact commit.

    A transient read error is not cached and leaves the attempt ineligible
    for this pass only. Missing, oversized or changed files and uncovered
    local references are durable verdicts for that commit.
    """
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        return ContentVerdict(False, ("run commit is not a full SHA",), now)
    digest = content_hash(content)
    if cache is not None:
        known = cache.get(commit, digest)
        if known is not None:
            return known
    mismatched = []
    workflow_text = None
    workflow = _workflow_path(content)
    for path, want in content:
        try:
            raw = forge._request("GET", forge.repo_path("/raw/" + urllib.parse.quote(path), repo),
                                 {"ref": commit}, head=MAX_FILE_BYTES + 1)
        except ForgejoError as error:
            if error.status == 404:
                mismatched.append(f"{path}: missing")
                continue
            return ContentVerdict(False, (f"{path}: unreadable",), now, unavailable=True)
        if len(raw) > MAX_FILE_BYTES:
            mismatched.append(f"{path}: exceeds {MAX_FILE_BYTES} bytes")
            continue
        got = sha256(raw).hexdigest()
        if got != want:
            mismatched.append(f"{path}: {want[:12]} != {got[:12]}")
        if path == workflow:
            workflow_text = raw.decode("utf-8", "replace")
    if workflow_text is not None:
        mismatched.extend(_uncovered(local_references(workflow_text), {path for path, _ in content}))
    verdict = ContentVerdict(not mismatched, tuple(bounded(item) for item in mismatched[:MAX_DETAIL_PATHS]), now)
    return cache.put(commit, digest, verdict) if cache is not None else verdict


def decision_status(verdict: ContentVerdict, now: int, stale_seconds: int = STALE_SECONDS) -> str:
    return "content_stale" if now - verdict.first_seen >= stale_seconds else "content_changed"
