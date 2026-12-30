"""Tiers that open as a queue backs up: their configuration, and which of them are open.

A tier list names groups of members, first tier first. A member no tier lists
belongs to the first tier: it is never held back.

A tier is open or closed to a consumer: whatever takes members, and can use
only some of them. The Firecracker scheduler's consumers are its placement
policies and its members are workers (``vm_tiers``, ``placement.tiers``); a
consumer may as well be a waiting job's label set, and a member a host.
The first tier a consumer can use is always open to it. Each later tier it
can use is open to it while that tier's queue is long enough, or its oldest
job has waited long enough (``open_when``), and the tier before it, among
those the consumer can use, is open to it too. A tier the consumer cannot
use is skipped, so it never holds that consumer back from a later one.

All of it is decided from the queues alone, each time it is asked: no tier
remembers that it was open. Nothing here knows how a queue is counted.
"""

from dataclasses import dataclass
import re

MAX_TIERS = 8
MAX_TIER_MEMBERS = 32
MAX_THRESHOLD = 10 ** 9
# A tier's or a member's name.
NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# What may open a tier. An unknown key is refused, so a config written for a
# later signal never runs here with that signal silently ignored.
SIGNALS = ("waiting", "oldest_wait_seconds")


@dataclass(frozen=True)
class Tier:
    name: str
    members: tuple
    open_when: dict | None  # ``None`` for the first tier, which is always open


def settings(tiers, *, members: str = "workers", where: str = "placement", key: str | None = None,
             extra: tuple = ()) -> tuple | None:
    """A reviewed tier list, first tier first, or ``None`` for none.

    ``members`` is the key each tier lists its members under, ``where`` the
    configuration object that holds the list and ``key`` the list's own key
    (``<where>.tiers`` unless given); all three only name the fault. ``extra``
    names keys of a tier that the caller reviews itself: they are let through.
    """
    if tiers is None:
        return None
    if (not isinstance(tiers, list) or not 1 <= len(tiers) <= MAX_TIERS
            or any(not isinstance(entry, dict) for entry in tiers)):
        raise ValueError(f"{key or where + '.tiers'} lists one to {MAX_TIERS} tier objects")
    takes = ("name", members, "open_when", *extra)
    found, placed = [], set()
    for index, entry in enumerate(tiers):
        if set(entry) - set(takes):
            raise ValueError(f"a {where} tier takes {', '.join(takes[:-1])} and {takes[-1]}")
        name, listed = entry.get("name"), entry.get(members)
        if not isinstance(name, str) or not NAME.fullmatch(name) or any(name == tier.name for tier in found):
            raise ValueError(f"each {where} tier needs its own name of 1 to 64 letters, digits, dots, "
                             "dashes or underscores")
        if (not isinstance(listed, list) or not 1 <= len(listed) <= MAX_TIER_MEMBERS
                or any(not isinstance(member, str) or not NAME.fullmatch(member) for member in listed)
                or len(set(listed)) != len(listed)):
            raise ValueError(f"{where} tier {name} lists one to {MAX_TIER_MEMBERS} distinct names in {members}")
        if placed & set(listed):
            raise ValueError(f"{where} tier {name} lists in {members} what an earlier tier has: "
                             + ", ".join(sorted(placed & set(listed))))
        placed |= set(listed)
        gate = entry.get("open_when")
        if index == 0:
            if "open_when" in entry:
                raise ValueError(f"{where} tier {name} is the first tier, which is always open: "
                                 "it takes no open_when")
        elif (not isinstance(gate, dict) or not gate or set(gate) - set(SIGNALS)
              or any(type(value) is not int or not 1 <= value <= MAX_THRESHOLD for value in gate.values())):
            raise ValueError(f"{where} tier {name} needs open_when with waiting, oldest_wait_seconds "
                             "or both, each a positive integer")
        found.append(Tier(name, tuple(listed), dict(gate) if index else None))
    return tuple(found)


def ranks(tiers: tuple) -> dict:
    """Each listed member's tier index. A member no tier lists belongs to the first tier (key ``None``)."""
    return {member: index for index, tier in enumerate(tiers) for member in tier.members} | {None: 0}


def holds(tiers: tuple, queues: list) -> list:
    """For each tier, whether its own ``open_when`` holds: ``True`` for the first tier.

    ``queues[index]`` is the ``(waiting, oldest_wait_seconds)`` tier ``index``
    is judged on. Any one condition is enough.
    """
    return [tier.open_when is None
            or waiting >= tier.open_when.get("waiting", waiting + 1)
            or oldest >= tier.open_when.get("oldest_wait_seconds", oldest + 1)
            for tier, (waiting, oldest) in zip(tiers, queues, strict=True)]


def open_to(tiers: tuple, held: list, usable) -> frozenset:
    """The indices of the tiers open to one consumer that can use the members ``usable``.

    ``held`` is ``holds``' answer. The first tier the consumer can use is
    open to it; each later one while its ``open_when`` holds and the one
    before it, of those the consumer can use, is open to it.
    """
    rank = ranks(tiers)
    opened = set()
    for at, index in enumerate(sorted({rank.get(member, rank[None]) for member in usable})):
        if at and not held[index]:
            break
        opened.add(index)
    return frozenset(opened)


def judge(tiers: tuple, queues: list, consumers: dict, *, members: str = "workers") -> list:
    """Every tier as a status view shows it, one row a tier.

    ``consumers`` maps each consumer to the members it can use, and
    ``queues`` is as for ``holds``. A row's ``open`` says whether the tier is
    open to at least one of these consumers; a tier none of them can use is
    closed. Each row lists the tier's members under ``members``, the queue
    it was judged on, and a short ``reason``.
    """
    held, rank = holds(tiers, queues), ranks(tiers)
    usable = [{rank.get(member, rank[None]) for member in listed} for listed in consumers.values()]
    opened = [open_to(tiers, held, listed) for listed in consumers.values()]
    view = []
    for index, (tier, (waiting, oldest)) in enumerate(zip(tiers, queues, strict=True)):
        gate, is_open = tier.open_when, any(index in found for found in opened)
        if not any(index in found for found in usable):
            reason = "no consumer can use it"
        elif gate is None:
            reason = "the first tier is always open"
        else:
            reason = ", ".join(
                ([f"{waiting} waiting of {gate['waiting']}"] if "waiting" in gate else [])
                + ([f"oldest waited {oldest} s of {gate['oldest_wait_seconds']}"]
                   if "oldest_wait_seconds" in gate else []))
            if held[index] and not is_open:
                reason += "; an earlier tier is closed to everything that can use it"
            elif is_open and not held[index]:
                reason += "; the first tier something can use"
        view.append({"name": tier.name, members: list(tier.members), "open": is_open, "open_when": gate,
                     "waiting": waiting, "oldest_wait_seconds": oldest, "reason": reason})
    return view
