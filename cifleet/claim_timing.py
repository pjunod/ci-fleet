"""Bounded local stage timing for one live owner claim.

Diagnostic only: it records monotonic stage times and this process's cgroup CPU
counters so a missed live-claim deadline can be attributed after the fact (the
owner journal purges released commands). It never raises into the claim path,
never extends or shortens authority, holds no credential or command payload, and
keeps at most ``KEEP`` records. Counters are read only where the caller asks;
inside the live window callers record the clock alone.
"""
import json
import os
from pathlib import Path
import re
import stat
import time

KEEP = 32
MAX_STAGES = 24
COUNTERS = ('usage_usec', 'nr_periods', 'nr_throttled', 'throttled_usec')


def cgroup_cpu_reader():
    """Resolve this process's cgroup v2 cpu.stat once; return a cheap reader or None."""
    try:
        line = next(l for l in Path('/proc/self/cgroup').read_text().splitlines() if l.startswith('0::'))
        relative = line.split(':', 2)[2].strip().lstrip('/')
        if '..' in Path(relative).parts:return None
        path = Path('/sys/fs/cgroup') / relative / 'cpu.stat'
        if not path.is_file():return None
    except (OSError, StopIteration, ValueError):
        return None
    def read():
        values = {}
        for row in path.read_text().splitlines():
            key, _, value = row.partition(' ')
            if key in COUNTERS:values[key] = int(value)
        return values or None
    return read


class ClaimTiming:
    def __init__(self, directory, command_id, *, clock=time.monotonic, wall=time.time, counters=None):
        self.directory = None if directory is None else Path(directory)
        self.command_id = command_id if isinstance(command_id, str) and re.fullmatch('[0-9a-f]{32}', command_id) else None
        self.clock, self.wall = clock, wall
        self.counters = self._safe(cgroup_cpu_reader) if counters is None else counters
        self.started_wall = self._safe(wall)
        self.stages = []
        self.notes = {}

    @classmethod
    def disabled(cls):
        return cls(None, None, counters=lambda: None)

    @staticmethod
    def _safe(function):
        try:return function()
        except Exception:return None

    def mark(self, stage, at=None, *, counters=True):
        """Record a stage. Pass counters=False inside the live window (clock only)."""
        try:
            if len(self.stages) >= MAX_STAGES:return
            cpu = self._safe(self.counters) if counters and self.counters is not None else None
            self.stages.append({'stage': str(stage)[:40], 'monotonic': self.clock() if at is None else float(at), 'cpu': cpu})
        except Exception:
            pass

    def note(self, **values):
        try:
            for key, value in values.items():
                if isinstance(value, (bool, int, float)) or value is None:self.notes[key[:40]] = value
                else:self.notes[key[:40]] = str(value)[:200]
        except Exception:
            pass

    def note_outcome(self, result):
        """Summarize an owner result without ever raising into the claim path."""
        try:
            detail = result.get('detail') if isinstance(result, dict) else None
            deferred = detail.get('deferred') if isinstance(detail, dict) else None
            text = ';'.join(str(v) for v in deferred)[:200] if isinstance(deferred, list) else None
            self.note(outcome=result.get('outcome') if isinstance(result, dict) else None, deferred=text or None)
        except Exception:
            pass

    def _private_directory(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(self.directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError('claim timing directory must be a private owned directory')

    def write(self):
        """Persist atomically and prune; any failure is swallowed."""
        if self.directory is None or self.command_id is None:return None
        temporary = None
        try:
            self._private_directory()
            name = f"{int(self.started_wall or 0)}-{self.command_id}.json"
            target = self.directory / name
            temporary = self.directory / ('.' + name + '.' + os.urandom(4).hex() + '.tmp')
            body = json.dumps({'schema': 1, 'command_id': self.command_id, 'started_wall': self.started_wall,
                               'stages': self.stages, 'notes': self.notes}, sort_keys=True).encode()
            fd = os.open(str(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                view = memoryview(body)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, target)
            temporary = None
            entries = [p for p in self.directory.iterdir() if p.is_file() and not p.is_symlink()]
            for stale in (p for p in entries if p.name.startswith('.') and p.name.endswith('.tmp')):
                stale.unlink()
            kept = sorted(p for p in entries if p.name.endswith('.json') and not p.name.startswith('.'))
            for old in kept[:-KEEP]:
                old.unlink()
            return target
        except Exception:
            return None
        finally:
            if temporary is not None:
                try:temporary.unlink()
                except OSError:pass
