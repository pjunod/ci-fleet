"""Repository job definitions and image metadata, independent of live placement."""

from __future__ import annotations

from contextlib import closing
from itertools import islice, product
import json
import re
import shlex
import sqlite3
from urllib.parse import urlsplit

from .forgejo import ForgejoError

WORKFLOW_DIRS = (".forgejo/workflows", ".github/workflows")
MAX_WORKFLOWS = 200
MAX_JOBS = 1500
MAX_IMAGES = 500
MAX_RECORD_BYTES = 2_000_000
# Sizing one attempt from its own commit reads a single workflow file.
HEAD_WORKFLOW_BYTES = 256_000
# A declared container below this is not a usable job; such a branch keeps the catalog size.
MIN_DECLARED_MIB = 128
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PIN = re.compile(r"@(" + DIGEST.pattern + r")$")
PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
MATRIX_VALUE = re.compile(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}")
MATRIX_LABELS = re.compile(r"\$\{\{\s*fromJSON\(matrix\.([\w-]+)\)\s*\}\}", re.I)
GITHUB_ONLY = re.compile(r"""^\s*github\.server_url\s*==\s*(['"])https://github\.com/?\1\s*$""")
CARGO_CACHE = "./.github/actions/cargo-cache"
PROFILE_LIMITS = {"vcpus": 256, "memory_mib": 1048576, "swap_mib": 1048576,
                  "disk_gib": 16384}


class Conflict(ValueError):
    """The catalog changed after the operator opened it."""


class ParserUnavailable(RuntimeError):
    """The host has not installed the catalog's YAML parser."""


def plain(value, maximum, *, field):
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise ValueError(f"Invalid {field}")
    return value.strip()


def workflow_path(value):
    value = plain(value, 240, field="workflow path")
    if (not PATH.fullmatch(value) or {"..", "."}.intersection(value.split("/"))
            or not value.endswith((".yml", ".yaml"))):
        raise ValueError("Invalid workflow path")
    return value


def job_key(branch, workflow, token):
    if not isinstance(token, str) or not JOB_ID.fullmatch(token):
        raise ValueError("Invalid workflow job ID")
    return f"{branch}:{workflow_path(workflow)}:{token}"


def _number(value, maximum, *, zero=False):
    minimum = 0 if zero else 1
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Expected a whole number between {minimum} and {maximum}")
    return value


def _profile(value):
    if not isinstance(value, dict) or value.keys() - PROFILE_LIMITS.keys():
        raise ValueError("Invalid resource profile")
    return {key: _number(size, PROFILE_LIMITS[key], zero=key == "swap_mib")
            for key, size in value.items() if size is not None}


def container_floor_mib(definition) -> int | None:
    """The smallest VM memory profile that can run a job's declared container, or None.

    A Firecracker guest gives its job container the VM's memory less the guest
    overhead (``firecracker_guest.CONTAINER_OVERHEAD_MIB``), and the runner
    refuses a workflow whose own ``--memory`` is larger than that: every attempt
    then fails at ``docker create``. A job that declares no container memory
    (host mode, or no limits) has no floor. The floor assumes the default capped
    container; an uncapped policy's container would still claim more memory than
    its VM has, so the floor is kept for it too.
    """
    from .firecracker_guest import CONTAINER_OVERHEAD_MIB

    declared = (definition or {}).get("declared_limits") or {}
    memory = declared.get("memory_mib")
    if type(memory) is not int or memory < MIN_DECLARED_MIB:
        return None
    return memory + CONTAINER_OVERHEAD_MIB


def undersized_profiles(record) -> list[dict]:
    """Catalog jobs whose saved profile is too small for the container their workflow declares.

    Only jobs still in their source are judged: a workflow that grows its
    container after the profile was saved is caught here, since a sync cannot
    refuse the source of truth.
    """
    found = []
    jobs = (record or {}).get("jobs") if isinstance(record, dict) else None
    for key, job in sorted((jobs or {}).items()) if isinstance(jobs, dict) else ():
        if not isinstance(job, dict) or job.get("missing_from_source"):
            continue
        profile, definition = job.get("profile"), job.get("definition")
        if not isinstance(profile, dict) or not isinstance(definition, dict):
            continue
        memory = profile.get("memory_mib")
        floor = container_floor_mib(definition)
        if type(memory) is int and floor is not None and memory < floor:
            found.append({"job": key, "profile_mib": memory, "needed_mib": floor,
                          "declared_mib": job["definition"]["declared_limits"]["memory_mib"]})
    return found


def orphaned_profiles(record) -> list[str]:
    """Catalog jobs with a saved profile whose workflow no longer defines them.

    A sync marks an entry missing_from_source when main renames the job, its
    job id or its workflow file. Placement skips such entries, so the profile
    no longer sizes anything, and the job under its new name has none until an
    operator gives it one. The collector syncs every new head, so nobody is
    watching when this happens.
    """
    jobs = (record or {}).get("jobs") if isinstance(record, dict) else None
    return [key for key, job in sorted((jobs or {}).items()) if isinstance(jobs, dict)
            if isinstance(job, dict) and job.get("missing_from_source") and job.get("profile")]


def _mib(value):
    match = re.fullmatch(r"(\d{1,8})([kmg]?)", value.lower())
    if not match:
        return None
    amount, unit = int(match[1]), match[2]
    numerator, denominator = {"": (1, 2**20), "k": (1, 1024), "m": (1, 1), "g": (1024, 1)}[unit]
    return (amount * numerator + denominator - 1) // denominator


def _container_limits(options):
    limits = {}
    if not isinstance(options, str):
        return limits
    try:
        words = iter(shlex.split(options))
        for word in words:
            flag, equals, value = word.partition("=")
            if flag in ("--cpus", "--memory", "--memory-swap"):
                limits[flag] = value if equals else next(words, "")
    except ValueError:
        return {}
    memory = _mib(limits.get("--memory", ""))
    combined = _mib(limits.get("--memory-swap", ""))
    cpu = limits.get("--cpus", "")
    result = {}
    if re.fullmatch(r"\d{1,5}(?:\.\d{1,6})?", cpu) and float(cpu) > 0:
        result["vcpus"] = float(cpu)
    if memory:
        result["memory_mib"] = memory
    if memory and combined is not None and combined >= memory:
        result["swap_mib"] = combined - memory
    return result


def _source_image(value):
    if isinstance(value, dict):
        value = value.get("image")
    if not isinstance(value, str) or len(value) > 500 or "${{ secrets." in value.lower():
        return None
    match = PIN.search(value)
    return {"reference": value, "digest": match[1] if match else None}


def _selector(value):
    if isinstance(value, str):
        return [value[:500]]
    if isinstance(value, list):
        return [name[:500] for name in value[:32] if isinstance(name, str)]
    return []


def _matrix(value, *, depth=0, budget=None):
    if budget is None:
        budget = iter(range(256))
    if depth > 4 or next(budget, None) is None:
        return None
    if isinstance(value, dict):
        return {key[:100]: _matrix(item, depth=depth + 1, budget=budget)
                for key, item in islice(value.items(), 32)
                if isinstance(key, str) and not re.search(r"secret|password|token", key, re.I)}
    if isinstance(value, list):
        return [_matrix(item, depth=depth + 1, budget=budget) for item in value[:64]]
    return value[:200] if isinstance(value, str) and "${{ secrets." not in value.lower() else None


def _events(value):
    if isinstance(value, dict):
        value = list(value)
    return _selector(value)


def _other_forge(condition):
    if not isinstance(condition, str) or "||" in condition:
        return False
    expression = condition.strip().removeprefix("${{").removesuffix("}}")
    return any(GITHUB_ONLY.fullmatch(term) for term in expression.split("&&"))


def _human_name(value):
    value = EXPRESSION.sub("", value)
    value = re.sub(r"\(\s*\)|[ _-]+$", "", value).strip()
    return value[:200]


def _job_name(workflow, token, job, single_job):
    value = job.get("name")
    if isinstance(value, str) and value.strip().casefold() != token.casefold():
        return _human_name(value) or workflow
    if single_job and workflow.casefold() != token.casefold():
        return workflow
    steps = job.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("name"), str) and "run" in step:
                title = _human_name(step["name"])
                if len(title.split()) > 1:
                    return title
    label = token.replace("_", " ").replace("-", " ").capitalize()
    return label if " " in label else f"{workflow} · {label}"


def _variants(matrix, selector):
    if not isinstance(matrix, dict):
        return []
    axes = {key: value for key, value in matrix.items() if key not in ("include", "exclude")}
    if any(not isinstance(values, list) or not values or
           any(not isinstance(value, str) for value in values) for values in axes.values()):
        return []
    included, excluded = matrix.get("include", []), matrix.get("exclude", [])
    if any(not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
           for rows in (included, excluded)):
        return []
    rows = list(islice(product(*axes.values()), 65)) if axes else []
    if len(rows) > 64 or len(included) > 64:
        return []
    variants = []
    originals = [dict(zip(axes, row)) for row in rows]
    originals = [row for row in originals if not any(
        all(row.get(k) == v for k, v in exclude.items()) for exclude in excluded)]
    variants.extend(dict(row) for row in originals)
    for include in included:
        matches = [index for index, row in enumerate(originals)
                   if all(key not in row or row[key] == value for key, value in include.items())]
        for index in matches:
            variants[index].update(include)
        if not matches:
            variants.append(include)
    if len(variants) > 64:
        return []
    result = []
    for row in variants:
        labels = []
        for label in selector:
            match = MATRIX_LABELS.fullmatch(label)
            if match and isinstance(row.get(match[1]), str):
                try:
                    names = json.loads(row[match[1]])
                    if isinstance(names, list) and all(isinstance(name, str) for name in names):
                        labels.extend(_selector(names))
                        continue
                except ValueError:
                    pass
            labels.append(MATRIX_VALUE.sub(lambda m: row[m[1]]
                          if isinstance(row.get(m[1]), str) else m[0], label))
        result.append({"values": row, "runner_labels": labels})
    return result


def _job_definition(branch, head, path, token, job, workflow, events, single_job, cargo_default):
    identity = job_key(branch, path, token)
    if not isinstance(job, dict):
        raise ValueError(f"Invalid job definition {path} / {token}")
    container = job.get("container")
    primary = _source_image(container)
    services = job.get("services")
    service_images = [_source_image(service) for service in islice(services.values(), 32)] if isinstance(services, dict) else []
    strategy = job.get("strategy")
    matrix = _matrix(strategy.get("matrix")) if isinstance(strategy, dict) else None
    labels = _selector(job.get("runs-on"))
    called = job.get("uses")
    forge_name = job.get("name")
    mode = ("other_forge" if _other_forge(job.get("if")) else
            "workflow_call" if isinstance(called, str) else
            "automatic" if any(event not in ("workflow_dispatch", "workflow_call") for event in events) else
            "manual" if "workflow_dispatch" in events else "reusable" if "workflow_call" in events else "unknown")
    declared = _container_limits(container.get("options")) if isinstance(container, dict) else {}
    for step in job.get("steps", []) if isinstance(job.get("steps"), list) else []:
        if not isinstance(step, dict) or step.get("uses") != CARGO_CACHE:
            continue
        inputs = step.get("with")
        disk = inputs.get("disk-gb", cargo_default) if isinstance(inputs, dict) else cargo_default
        if isinstance(disk, str) and re.fullmatch(r"[1-9]\d{0,4}", disk):
            declared["disk_gib"] = max(declared.get("disk_gib", 0), int(disk))
    return identity, {
        "branch": branch, "commit": head, "workflow": path, "job_id": token,
        "name": _job_name(workflow, token, job, single_job), "workflow_name": workflow,
        "forge_name": forge_name[:200] if isinstance(forge_name, str) else token,
        "trigger": mode, "events": events,
        "runner_labels": labels, "variants": _variants(matrix, labels),
        "timeout_minutes": job.get("timeout-minutes") if isinstance(job.get("timeout-minutes"), str) else None,
        "matrix": matrix,
        "uses": job.get("uses", "")[:250] if isinstance(job.get("uses", ""), str) else "",
        "declared_limits": declared,
        "images": [image for image in (primary, *service_images) if image is not None],
    }


def _called_workflows(records):
    call_targets = {record["workflow"] for record in records.values() if "workflow_call" in record["events"]}
    automatic_roots = {
        record["workflow"] for record in records.values()
        if any(event not in ("workflow_dispatch", "workflow_call") for event in record["events"])
    }
    origins = {root: {root} for root in automatic_roots}
    calls = [(record["workflow"], record["uses"].removeprefix("./")) for record in records.values()
             if record["trigger"] == "workflow_call" and record["uses"].startswith("./")]
    changed = True
    while changed:
        changed = False
        for workflow, target in calls:
            if workflow not in origins or target not in call_targets:
                continue
            current = origins.setdefault(target, set())
            if not origins[workflow] <= current:
                current.update(origins[workflow])
                changed = True
    for record in records.values():
        parents = origins.get(record["workflow"], set()) - {record["workflow"]}
        record["entrypoints"] = sorted(parents)
        if record["workflow"] in origins and record["trigger"] in ("manual", "reusable"):
            record["trigger"] = "called_automatically"


def _load_workflow(yaml, loader, source, path):
    """One workflow document, its YAML structure bounded before mappings are built."""
    try:
        # Bound aliases and nested structures before constructing mappings.
        depth = aliases = 0
        for event in yaml.parse(source, Loader=loader):
            if isinstance(event, yaml.AliasEvent):
                aliases += 1
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
            if isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
            if depth > 32 or aliases > 64:
                raise ValueError(f"Workflow exceeds the YAML structure limit: {path}")
        document = yaml.load(source, Loader=loader)
    except (yaml.YAMLError, TypeError, RecursionError):
        raise ValueError(f"Cannot read workflow YAML: {path}") from None
    if document is not None and (not isinstance(document, dict) or not isinstance(document.get("jobs"), dict)):
        raise ValueError(f"Workflow has no jobs mapping: {path}")
    return document


def declared_job_size(forge, repo, commit, workflow, job_name):
    """(vCPUs, container MiB) that one job's container options declare at ``commit``, or None.

    ``workflow`` is the workflow file name and ``job_name`` the Forgejo job name
    a placement policy names (a matrix name matches each of its expansions). The
    job must match exactly one job of that file and declare a whole number of
    CPUs and a memory limit; anything else is None, and the caller keeps the
    catalog's size.
    """
    return declared_job(forge, repo, commit, workflow, job_name)[0]


def declared_job(forge, repo, commit, workflow, job_name):
    """``(declared_job_size, guest)`` for one job at ``commit``, from one read.

    ``guest`` is ``(vCPUs, MiB)`` of the smallest guest its container fits:
    whole vCPUs for ``--cpus`` and ``--memory`` plus the guest overhead, 0 for a
    dimension it leaves out (no container at all is ``(0, 0)``). It is None only
    when the job cannot be found as exactly one job of the file. A label class
    judges its ceiling by it, so a commit that drops or loosens its limits is
    read as it is, not as the catalog branch has it.
    """
    from math import ceil
    from .firecracker_guest import CONTAINER_OVERHEAD_MIB
    from .scheduler_plane import job_name_matches

    try:
        import yaml
    except ImportError:
        raise ParserUnavailable("Install python3-yaml to size jobs from their own workflow") from None
    if not re.fullmatch(r"[0-9a-f]{40}", commit or "") or not PATH.fullmatch(workflow or ""):
        return None, None
    source = None
    for folder in WORKFLOW_DIRS:
        try:
            source = forge.file(f"{folder}/{workflow}", commit, repo, max_bytes=HEAD_WORKFLOW_BYTES)
            break
        except ForgejoError as error:
            if error.status != 404:
                raise
    if source is None:
        return None, None
    loader = getattr(yaml, "CBaseLoader", yaml.BaseLoader)
    document = _load_workflow(yaml, loader, source, workflow)
    if document is None:
        return None, None
    matches = []
    for token, job in document["jobs"].items():
        if not isinstance(job, dict):
            continue
        name = job.get("name") if isinstance(job.get("name"), str) else str(token)
        strategy = job.get("strategy")
        matrix = _matrix(strategy.get("matrix")) if isinstance(strategy, dict) else None
        if job_name_matches(name[:200], job_name, bool(matrix)):
            matches.append(job)
    if len(matches) != 1:
        return None, None
    container = matches[0].get("container")
    limits = _container_limits(container.get("options")) if isinstance(container, dict) else {}
    vcpus, memory = limits.get("vcpus"), limits.get("memory_mib")
    guest = (ceil(vcpus) if vcpus else 0,
             memory + CONTAINER_OVERHEAD_MIB if memory and memory >= MIN_DECLARED_MIB else 0)
    if vcpus is None or memory is None or vcpus != int(vcpus) or vcpus < 1 or memory < MIN_DECLARED_MIB:
        return None, guest
    return (int(vcpus), memory), guest


def read_definitions(forge, repo, branch, dirs=WORKFLOW_DIRS, *, head=None):
    """Read one complete, commit-pinned view before changing saved state.

    ``head`` pins the read to a commit the caller already resolved for ``branch`` (the collector's
    source refresh); without it the branch head is read here."""
    try:
        import yaml
    except ImportError:
        raise ParserUnavailable("Install python3-yaml on the collector to sync Forgejo workflows") from None
    head = head or forge.head(branch, repo)
    if not re.fullmatch(r"[a-f0-9]{40,64}", head or ""):
        raise ValueError("Forgejo did not return an immutable workflow revision")
    for folder in dirs:
        try:
            paths = forge.directory(folder, head, repo)
            break
        except ForgejoError as error:
            if error.status != 404:
                raise
    else:
        paths = []
    files = sorted(path for path in paths if path.endswith((".yml", ".yaml")))
    if len(files) > MAX_WORKFLOWS:
        raise ValueError("Repository exceeds the catalog workflow limit")
    records = {}
    source_bytes = 0
    projected_bytes = 0
    loader = getattr(yaml, "CBaseLoader", yaml.BaseLoader)
    cargo_default = None
    cargo_checked = False
    for path in files:
        source = forge.file(path, head, repo, max_bytes=512_000)
        source_bytes += len(source.encode())
        if source_bytes > 4_000_000:
            raise ValueError("Repository exceeds the workflow source byte limit")
        document = _load_workflow(yaml, loader, source, path)
        if document is None:
            continue
        if not cargo_checked and CARGO_CACHE in source:
            cargo_checked = True
            try:
                action = forge.file(CARGO_CACHE[2:] + "/action.yml", head, repo, max_bytes=32000)
                data = yaml.load(action, Loader=loader)
                cargo_default = data["inputs"]["disk-gb"].get("default")
            except (yaml.YAMLError, AttributeError, KeyError, TypeError):
                pass
            except ForgejoError as error:
                if error.status != 404:
                    raise
        workflow = document.get("name")
        workflow = _human_name(workflow) if isinstance(workflow, str) else ""
        workflow = workflow or path.rsplit("/", 1)[-1].removesuffix(".yaml").removesuffix(".yml").replace("-", " ")
        events = _events(document.get("on"))
        single_job = len(document["jobs"]) == 1
        for token, job in document["jobs"].items():
            identity, record = _job_definition(branch, head, path, token, job, workflow, events, single_job, cargo_default)
            records[identity] = record
            projected_bytes += len(json.dumps(record).encode())
            if len(records) > MAX_JOBS or projected_bytes > MAX_RECORD_BYTES:
                raise ValueError("Repository exceeds the catalog job or byte limit")
    _called_workflows(records)
    return head, records


def _image_details(body):
    digest = body.get("digest", "")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Image digest must be sha256 followed by 64 lowercase hex digits")
    kind = body.get("kind", "")
    if kind not in ("toolchain", "vm-base"):
        raise ValueError("Select a toolchain or VM base image")
    result = {"digest": digest, "kind": kind}
    for key, length in {"name": 200, "architecture": 80, "build_source": 500,
                        "inventory": 32000, "sbom": 1000, "created": 64}.items():
        result[key] = plain(body.get(key, ""), length, field=key)
    if not result["name"]:
        raise ValueError("An image name is required")
    if result["sbom"]:
        url = urlsplit(result["sbom"])
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            raise ValueError("Use an HTTP or HTTPS SBOM link without credentials")
    result["size_bytes"] = (_number(body["size_bytes"], 2**50) if body.get("size_bytes") is not None else None)
    return result


class Catalog:
    """One versioned document per repository. Writes use SQLite transactions and CAS."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS job_image_catalog (
                repo TEXT PRIMARY KEY, revision INTEGER NOT NULL, document TEXT NOT NULL
            )""")

    @staticmethod
    def _read(db, repo):
        row = db.execute("SELECT revision, document FROM job_image_catalog WHERE repo = ?", (repo,)).fetchone()
        return (row[0], json.loads(row[1])) if row else (0, {"source": {}, "jobs": {}, "images": {}, "removed": {}})

    @staticmethod
    def _projection(revision, record):
        images = record["images"]
        for image in images.values():
            image["jobs"] = []
        for key, job in record["jobs"].items():
            source = job.get("definition") or {}
            refs = job.get("image_digests", []) + [
                image["digest"] for image in source.get("images", []) if image["digest"]
            ]
            for digest in dict.fromkeys(refs):
                if digest in images:
                    images[digest]["jobs"].append(key)
        return {"revision": revision, **record}

    def revision(self, repo) -> int:
        """The repository's catalog revision (0 before its first write), without loading the document."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT revision FROM job_image_catalog WHERE repo = ?", (repo,)).fetchone()
            return row[0] if row else 0

    def source(self, repo, branch):
        """(revision, commit the branch's definitions were last synced from); (0, None) before any write."""
        with closing(sqlite3.connect(self.path)) as db:
            revision, record = self._read(db, repo)
        return revision, (record["source"].get(branch) or {}).get("commit")

    def view(self, repo):
        with closing(sqlite3.connect(self.path)) as db:
            return self._projection(*self._read(db, repo))

    def apply(self, repo, branch, body, actor, now, *, definitions=None):
        revision = _number(body.get("revision"), 2**53 - 1, zero=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current, record = self._read(db, repo)
            if current != revision:
                raise Conflict("Catalog changed. Reload it before saving again.")
            self._edit(record, branch, body, actor, now, definitions)
            if (len(record["jobs"]) + len(record["removed"]) > MAX_JOBS
                    or len(record["images"]) > MAX_IMAGES):
                raise ValueError("Catalog exceeds its entry limit")
            serialized = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            if len(serialized.encode()) > MAX_RECORD_BYTES:
                raise ValueError("Catalog exceeds its storage limit")
            db.execute("""INSERT INTO job_image_catalog VALUES (?, ?, ?)
                ON CONFLICT(repo) DO UPDATE SET revision=excluded.revision, document=excluded.document""",
                       (repo, current + 1, serialized))
            return self._projection(current + 1, record)

    @staticmethod
    def _edit(record, branch, body, actor, now, definitions):
        jobs, images, removed = (record[key] for key in ("jobs", "images", "removed"))
        action = body.get("action")
        stamp = {"actor": actor, "updated_at": now}
        if action == "sync":
            head, incoming = definitions
            for key, job in jobs.items():
                if job.get("definition") and job["definition"]["branch"] == branch:
                    job["missing_from_source"] = key not in incoming
            for key, definition in incoming.items():
                if key in removed:
                    continue
                job = jobs.setdefault(key, {"name": "", "profile": {}, "image_digests": [], "evidence": ""})
                job.update(definition=definition, missing_from_source=False)
                for image in definition["images"]:
                    digest = image["digest"]
                    if digest and digest not in images:
                        images[digest] = {"digest": digest, "name": image["reference"], "kind": "toolchain"}
            record["source"][branch] = {"commit": head, **stamp}
            return
        if action in ("save_job", "remove_job"):
            key = job_key(branch, body.get("workflow"), body.get("job_id"))
            if action == "remove_job":
                if key not in jobs:
                    raise ValueError("Job is not in this catalog")
                if jobs.pop(key).get("definition"):
                    removed[key] = stamp
                return
            name = plain(body.get("name", ""), 200, field="job name")
            digests = body.get("image_digests", [])
            if (not isinstance(digests, list) or len(digests) > 16
                    or any(not isinstance(digest, str) or digest not in images for digest in digests)):
                raise ValueError("Select existing catalog images")
            profile = _profile(body.get("profile", {}))
            definition = jobs.get(key, {}).get("definition")
            floor = container_floor_mib(definition)
            stored = (jobs.get(key, {}).get("profile") or {}).get("memory_mib")
            # Only a save that sets or changes the memory is judged: an entry a later workflow change
            # outgrew can still be renamed or re-documented (drift reports it as catalog_undersized).
            memory = profile.get("memory_mib")
            if floor is not None and memory is not None and memory < floor and memory != stored:
                declared = definition["declared_limits"]["memory_mib"]
                raise ValueError(
                    f"A {profile['memory_mib']} MiB profile cannot run this job: its workflow declares a "
                    f"{declared} MiB container (--memory) and the guest gives the container the VM less "
                    f"{floor - declared} MiB, so every attempt would fail at docker create. Use at least "
                    f"{floor} MiB, or shrink the workflow's --memory on {definition.get('branch') or branch} first.")
            job = jobs.setdefault(key, {})
            job.update(name=name, profile=profile,
                       evidence=plain(body.get("evidence", ""), 2000, field="profile evidence"),
                       image_digests=list(dict.fromkeys(digests)),
                       workflow=body["workflow"], job_id=body["job_id"], branch=branch, **stamp)
            removed.pop(key, None)
            return
        if action == "save_image":
            image = _image_details(body)
            images[image["digest"]] = {**image, **stamp}
            return
        if action == "remove_image":
            digest = body.get("digest")
            if not isinstance(digest, str) or digest not in images:
                raise ValueError("Image is not in this catalog")
            for job in jobs.values():
                refs = (job.get("definition") or {}).get("images", [])
                if digest in job.get("image_digests", []) or any(digest == ref["digest"] for ref in refs):
                    raise ValueError("Image is referenced by a catalog job")
            del images[digest]
            return
        raise ValueError("Unknown catalog operation")
