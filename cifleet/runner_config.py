"""Pure helpers for a host-mode runner's `config.yml` shutdown policy.

forgejo-runner reads `runner.shutdown_timeout` (default 0 = cancel the running
job on SIGTERM). A systemd unit's `TimeoutStopSec` only bounds how long systemd
waits before SIGKILL; it does not make the runner wait. The two must agree, so
the agent derives the runner's value from the unit's effective TimeoutStopSec
and edits only that one key. No YAML parser: the file is hand-written or
generated, and everything but the key is preserved byte for byte.

Python 3.9 compatible.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import shlex

from .discover import flag_value

_SPAN_UNITS = {"us": 1e-6, "usec": 1e-6, "ms": 1e-3, "msec": 1e-3, "s": 1, "sec": 1, "second": 1, "seconds": 1,
               "m": 60, "min": 60, "minute": 60, "minutes": 60, "h": 3600, "hr": 3600, "hour": 3600,
               "hours": 3600, "d": 86400, "day": 86400, "days": 86400, "w": 604800, "week": 604800,
               "weeks": 604800}
_GO_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}
_VALUE = r"(?:\"([^\"]*)\"|'([^']*)'|([^\s#]*))(.*)$"
_KEY = re.compile(r"^(\s*shutdown_timeout:[ \t]*)" + _VALUE)
_LIMIT_KEY = re.compile(r"^(\s*timeout:[ \t]*)" + _VALUE)
DEFAULT_JOB_LIMIT = 3 * 3600  # forgejo-runner's own default for `runner.timeout`


def parse_systemd_timespan(text: str) -> int | None:
    """Whole seconds of a `systemctl show` timespan ("30min", "1h 30min"); None for infinity/unparseable."""
    text = text.strip()
    if not text or text == "infinity":
        return None
    total = 0.0
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zµμ]+)", text)
    if not parts or re.sub(r"(\d+(?:\.\d+)?)\s*([a-zµμ]+)\s*", "", text):
        return None
    for number, unit in parts:
        if unit not in _SPAN_UNITS:
            return None
        total += float(number) * _SPAN_UNITS[unit]
    return int(total) if int(total) > 0 else None  # 0 (or under a second) is "no timeout" to systemd


def parse_systemd_utc(text: str) -> float | None:
    """Epoch seconds of a `systemctl show --timestamp=us+utc` value ("Mon 2026-12-21 22:00:00.123456 UTC")."""
    found = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{1,6}) UTC$", text.strip())
    if not found:
        return None
    try:
        return datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def parse_go_duration(text: str) -> float | None:
    """Seconds of a Go duration ("30m", "1h30m", "0"); None if it is not one."""
    text = (text or "").strip()
    if text in ("0", "+0", "-0"):
        return 0.0
    if not re.fullmatch(r"(?:\d+(?:\.\d+)?(?:ns|us|µs|μs|ms|s|m|h))+", text):
        return None
    return sum(float(n) * _GO_UNITS[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)(ns|us|µs|μs|ms|s|m|h)", text))


def format_go_duration(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return ("%dh" % hours if hours else "") + ("%dm" % minutes if minutes else "") + (
        "%ds" % secs if secs or not (hours or minutes) else "")


def exec_config_path(exec_start: str, workdir: str = "") -> str | None:
    """The `-c`/`--config` file of a unit's `systemctl show -p ExecStart` value."""
    match = re.search(r"argv\[\]=([^;]*?)\s*(?:;|\})", exec_start)
    if not match:
        return None
    try:
        args = shlex.split(match.group(1))
    except ValueError:
        return None
    if "daemon" in args:  # `sh -c "exec forgejo-runner daemon ..."` must not match sh's own -c
        args = args[args.index("daemon") + 1:]
    path = flag_value(args, "-c") or flag_value(args, "--config")
    if not path:
        path = next((a.split("=", 1)[1] for a in args if a.startswith("--config=")), None)
    if path and re.search(r"[$%]", path):
        return None  # an environment or specifier path cannot be resolved here
    if path and not path.startswith("/") and workdir and workdir != "/":
        path = workdir.rstrip("/") + "/" + path
    return path


def _content(line: str) -> str:
    # A `#` inside a quoted scalar is cut too; harmless for the keys read here.
    return line.split("#", 1)[0].rstrip()


def _runner_block(lines: list[str]) -> tuple[int, int] | None:
    """(index of the top-level `runner:` line, index just past its block); None if absent or not a block."""
    start = None
    for index, line in enumerate(lines):
        content = _content(line)
        if not content.strip():
            continue
        depth = len(content) - len(content.lstrip())
        if start is None:
            if depth == 0 and content.startswith("runner:"):
                if content != "runner:":
                    raise ValueError("runner is not a block mapping")
                start = index
        elif depth == 0:
            return start, index
    return (start, len(lines)) if start is not None else None


def shutdown_timeout(text: str) -> str | None:
    """The configured `runner.shutdown_timeout` as written, or None when unset."""
    return _setting(text, _KEY)


def job_limit(text: str) -> float | None:
    """Seconds the runner lets one job run (`runner.timeout`, else its default); None when that cannot be told."""
    lines = text.splitlines()
    try:
        block = _runner_block(lines)
    except ValueError:
        return None
    if block and not _plain_keys(lines[block[0] + 1:block[1]]):
        return None  # the key can be there in a form _setting does not see
    value = _setting(text, _LIMIT_KEY)
    if value is None:
        return DEFAULT_JOB_LIMIT
    seconds = parse_go_duration(value)
    return DEFAULT_JOB_LIMIT if seconds == 0 else seconds  # the runner reads 0 as unset


def _plain_keys(block: list[str]) -> bool:
    """Whether every key of a block is a plain `key:`: not quoted, explicit (`?`), merged (`<<`) or spaced (`key :`)."""
    contents = [content for content in map(_content, block) if content.strip()]
    child = len(contents[0]) - len(contents[0].lstrip()) if contents else 0
    return all(re.match(r"(?:[A-Za-z_][\w-]*:(?:\s|$)|- |-$)", content.lstrip())
               for content in contents if len(content) - len(content.lstrip()) <= child)


def _setting(text: str, key: re.Pattern) -> str | None:
    lines = text.splitlines()
    try:
        block = _runner_block(lines)
    except ValueError:
        return None
    if block is None:
        return None
    indent = None
    for line in lines[block[0] + 1:block[1]]:
        content = _content(line)
        if not content.strip():
            continue
        depth = len(content) - len(content.lstrip())
        indent = depth if indent is None else indent
        match = key.match(line) if depth == indent else None
        if match:
            return next(g for g in match.group(2, 3, 4) if g is not None)
    return None


def with_shutdown_timeout(text: str, value: str) -> str:
    """`text` with `runner.shutdown_timeout: value`; every other byte is unchanged.

    Raises ValueError for a layout it will not guess at (a flow-style `runner:`).
    """
    lines = text.splitlines(keepends=True)
    block = _runner_block([line.rstrip("\r\n") for line in lines])
    if block is None:
        tail = "" if not text or text.endswith("\n") else "\n"
        return text + tail + "runner:\n  shutdown_timeout: %s\n" % value
    start, end = block
    indent = None
    for index in range(start + 1, end):
        content = _content(lines[index].rstrip("\r\n"))
        if not content.strip():
            continue
        depth = len(content) - len(content.lstrip())
        indent = depth if indent is None else indent
        match = _KEY.match(lines[index].rstrip("\r\n")) if depth == indent else None
        if match:
            newline = lines[index][len(lines[index].rstrip("\r\n")):]
            lines[index] = match.group(1) + value + match.group(5) + newline
            return "".join(lines)
    newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
    if not lines[start].endswith("\n"):
        lines[start] += newline
    lines.insert(start + 1, " " * (indent or 2) + "shutdown_timeout: " + value + newline)
    return "".join(lines)



# -- labels and execution backend ----------------------------------------------
# forgejo-runner (internal/pkg/labels) reads a label as `name[:scheme[://arg]]`. A label with no
# scheme runs jobs in a Docker container (`docker` is the parser's default), `host` runs a job
# that declares no container directly on the runner's machine.
# No YAML parser here either: a layout these helpers do not recognise for certain is reported as
# unreadable (None), never guessed, because a wrong scheme would accuse or clear the wrong runner.
MAX_LABELS = 64
# A plain scalar a label can be: no leading YAML indicator, and nothing that starts a structure,
# a comment (` #`) or a mapping (`: `) inside it. `@`, `:` and `/` are ordinary there (an image digest).
_PLAIN = re.compile(r"[A-Za-z0-9_.](?:[^\s{}\[\]\"'`,#]|(?<=\S)#)*")


def label_backend(label: str) -> tuple[str, str]:
    """(name, scheme) of one configured label; the scheme of a bare name is `docker`."""
    name, _, rest = label.strip().partition(":")
    scheme = rest.partition(":")[0].partition("?")[0].strip()
    return name.strip()[:100], (scheme or "docker")[:32]


def _uncommented(line: str) -> str:
    """`line` without its comment; a `#` inside quotes, or not preceded by a space, is not one."""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index].rstrip()
    return line.rstrip()


def _item(text: str) -> str | None:
    """One label scalar: plain or quoted. None for anything else (anchors, tags, nested structures)."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'" and text[0] not in text[1:-1]:
        return text[1:-1].strip()
    # `- general:` is a mapping with an empty value, not a label.
    return text if _PLAIN.fullmatch(text) and not text.endswith(":") else None


def _top_block(lines: list[str], key: str) -> list[str] | None:
    """The lines inside the top-level block mapping `key:`; [] when absent, None when it is not a block."""
    inside, found = False, []
    for line in lines:
        content = _uncommented(line)
        if not content.strip() or content.strip() in ("---", "..."):
            continue
        if content[0] not in " \t":
            if inside:
                break
            if content.startswith(key + ":"):
                if content != key + ":":
                    return None
                inside = True
        elif inside:
            found.append(content.expandtabs(8))
    return found


def _label_lists(block: list[str], *, direct: bool) -> list[list[str]] | None:
    """Every `labels:` list in a block (only the block's own children when `direct`); None if one is unreadable."""
    lists = []
    child = len(block[0]) - len(block[0].lstrip()) if block else 0
    for index, content in enumerate(block):
        stripped = content.strip()
        depth = len(content) - len(content.lstrip())
        if not stripped.startswith("labels:") or (direct and depth != child):
            continue
        value = stripped[len("labels:"):].strip()
        rest = block[index + 1:]
        if value.startswith("["):
            for following in rest[:MAX_LABELS + 2]:
                if "]" in value:
                    break
                value += " " + following.strip()
            if not value.endswith("]") or value.count("]") != 1:
                return None
            raw = [part for part in value[1:-1].split(",") if part.strip()]
        elif value:
            return None  # a scalar, an anchor or an alias where a list belongs
        else:
            raw = []
            for following in rest:
                inner = following.strip()
                inner_depth = len(following) - len(following.lstrip())
                if inner_depth < depth or (inner_depth == depth and not inner.startswith("-")):
                    break
                if not inner.startswith("-"):
                    return None  # a nested structure, not a list of labels
                raw.append(inner[1:])
        items = [_item(part) for part in raw]
        if len(items) > MAX_LABELS or any(item is None for item in items):
            return None
        lists.append([item for item in items if item])
    return lists


def configured_labels(text: str) -> list[str] | None:
    """The labels a config.yml declares: its server connection's own, else `runner.labels`.

    [] when the file declares none (the runner then uses its `.runner` registration); None when
    the file's layout is not one read here for certain, or connections declare different lists.
    """
    lines = text.splitlines()
    server, runner = _top_block(lines, "server"), _top_block(lines, "runner")
    if server is None or runner is None:
        return None
    of_connections = _label_lists(server, direct=False)
    of_runner = _label_lists(runner, direct=True)
    if of_connections is None or of_runner is None or len(of_runner) > 1:
        return None
    of_connections = [labels for labels in of_connections if labels]
    if len({tuple(labels) for labels in of_connections}) > 1:
        return None
    return of_connections[0] if of_connections else (of_runner[0] if of_runner else [])


def execution(config_text: str | None, registration_labels: list) -> dict | None:
    """How a runner executes each label: {"labels": {name: scheme}, "source"}; None if not known for certain.

    `config_text` is None only when the runner has no config file; an unreadable one is the caller's None.
    """
    labels = configured_labels(config_text) if config_text is not None else []
    if labels is None:
        return None
    source = "config"
    if not labels:
        labels = [label for label in registration_labels if isinstance(label, str)][:MAX_LABELS]
        source = "registration"
    pairs = [label_backend(label) for label in labels]
    if not pairs or any(not name for name, _ in pairs):
        return None
    return {"labels": dict(pairs), "source": source}


def host_workdir_parent(text: str) -> str | None:
    """`host.workdir_parent` when it is set to an absolute path; None otherwise.

    A host-mode job's workspace (RUNNER_WORKSPACE, what plurx's `ci-require-disk` measures) lives under
    it, and it can be on another filesystem than the unit's WorkingDirectory. Anything this reader cannot
    be sure of (a variable, a relative path, a flow mapping) is None, never a guess.
    """
    block = _top_block(text.splitlines(), "host")
    if not block:
        return None
    child = len(block[0]) - len(block[0].lstrip())
    for content in block:
        depth = len(content) - len(content.lstrip())
        key, _, value = content.strip().partition(":")
        if depth == child and key == "workdir_parent":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif re.search(r"[\s{}\[\]\"'`,&*!|>%@]", value):
                return None  # not a plain path scalar
            return value if value.startswith("/") and "$" not in value and "\x00" not in value else None
    return None
