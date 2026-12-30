"""Runner tiers (``runner_tiers`` in the collector's config): static runners kept for when jobs back up.

The Firecracker scheduler's tiers (``placement.tiers``, ``vm_tiers``) gate the
workers it places on. A static Forgejo runner takes its jobs from the forge by
label, so nothing chooses which runner gets a job: a runner is in a tier's
reach only while it is in service. So the runners of a host in a closed tier
are paused while idle, and resumed when the tier opens. The rules that open a
tier are the scheduler's (``tiers``): the consumers are the waiting jobs, and
the members are hosts.

The collector decides, here, from the queue it already classified; each host
agent carries the decision out through its own pause marker (``agent.py``
``hold_tiers``). What the agent gets is desired state, not a command: the
runners to hold now, and how old that decision is.

* A waiting job is looked at while it waits for a static runner (``WAITING``)
  and a registered static runner carries its labels. The hosts it can use are
  those runners' hosts, whatever state the runners are in.
* A tier is judged on the jobs that can use one of its hosts and wait because
  the runners able to take them are busy or out (``COUNTED``). A job that was
  only just queued, or that an idle runner has not fetched, is no backlog.
* A runner is wanted while its host's tier is open to a job it could take, or
  while a job it could take has no runner to go to in the tiers open to it
  (every one is offline, paused for another reason, or cannot start): a job
  only a gated machine can run gets that machine.
* A runner is held once it has been unwanted for its tier's
  ``close_after_seconds`` without a break, and wanted again at once. The
  clocks are in memory: after a restart no runner is newly held until it has
  been seen unwanted for the whole period. One its agent already holds for
  its tier simply stays held while it is unwanted.
* A held runner whose resume the claims ledger would refuse (a host claim
  took the room it had promised) stays held, and is no runner to go to. So
  does one that a disruptive intent covers.

Only a runner on a host of a later tier that a host agent reports is ever
held. A host no tier lists is in the first tier.
"""

from dataclasses import dataclass, field

from . import tiers

# Of the answer a host agent gets (Collector.accept_report, ``runner_tiers``). 1 listed the runners to
# ``hold``; 2 adds ``runners``, what the judgment said of each one, and ``pending`` before the first judgment.
VERSION = 2
HOLD = "tier"  # the ``hold`` of the agent's own pause marker for a runner whose tier is closed (agent.TIER_HOLD)
ACTOR = "ci-fleet-agent"  # who that marker names (agent.SELF_ACTOR)
CLOSE_AFTER = 600  # seconds a runner is unwanted before it is held, unless its tier says otherwise
MIN_CLOSE_AFTER = 60
# How long a host agent acts on a decision (agent.TIER_FRESH). A decision is made once a poll, and a poll
# is 5 s when the forge is quick but outlasts 15 s while the forge shares a busy host (collector.py,
# RUN_JOBS_WORKERS), and a failed one makes none. 90 s rides out two polls of 40 s, or a restart of the
# collector, before any agent starts what it holds. A gap between two judgments longer than this has let
# the agents resume what they held, so the closing clocks start again after it.
FRESH_SECONDS = 90
# A runner its tier hold just released is starting: it counts as there for its jobs this long, offline or not.
RETURN_SECONDS = 60
# One that waits for the VMs on its host to finish (the agent's ``waiting_turn``) counts as there this long: a
# shard takes 12 minutes and 1 in 20 over 22. After that its jobs may open other tiers, and it is reported offline.
TURN_SECONDS = 1800
# The why-waiting classes (fleet.classify) that wait for a static runner: the jobs a runner can be wanted for.
WAITING = frozenset({"offline_only", "busy", "not_picked_up", "queued"})
# Those that wait because the runners able to take them are busy or out: the backlog a tier is judged on.
# A push queues a dozen jobs at once for one poll, and a job no idle runner fetches waits without end:
# neither says the runners in service are too few.
COUNTED = frozenset({"offline_only", "busy"})
HELD, WANTED, CLOSING = "hold", "wanted", "closing"  # what a judgment says of a runner (the answer's ``runners``)


@dataclass(frozen=True)
class Settings:
    tiers: tuple  # of tiers.Tier, whose members are host names as the config spells them
    close_after: tuple  # seconds, one for each tier; 0 for the first, which is never closed
    alias: dict = field(default_factory=dict)  # a member the collector's ``hosts`` names -> that host's alias


@dataclass
class Memory:
    """What the collector keeps between two judgments. In memory only."""
    unwanted: dict = field(default_factory=dict)  # gated runner -> since when it has been unwanted without a break
    held: set = field(default_factory=set)  # runners last seen held for their tier
    returning: dict = field(default_factory=dict)  # runner -> when it was first seen released and not yet online
    judged: int | None = None
    # What the last judgment said of each runner it could speak for: {"state", "tier"} and, held, "reason".
    states: dict = field(default_factory=dict)


def settings(listed, hosts: dict | None = None) -> Settings | None:
    """The reviewed ``runner_tiers``, or ``None`` without the key.

    ``hosts`` is the collector's ``hosts`` config: two names of one physical
    host (a forge token and its alias) are one member, listed once.
    """
    found = tiers.settings(listed, members="hosts", where="runner_tiers", key="runner_tiers",
                           extra=("close_after_seconds",))
    if found is None:
        return None
    close = []
    for index, (entry, tier) in enumerate(zip(listed, found)):
        if not index:
            if "close_after_seconds" in entry:
                raise ValueError(f"runner_tiers tier {tier.name} is the first tier, which never closes: "
                                 "it takes no close_after_seconds")
            close.append(0)
            continue
        after = entry.get("close_after_seconds", CLOSE_AFTER)
        if type(after) is not int or not MIN_CLOSE_AFTER <= after <= tiers.MAX_THRESHOLD:
            raise ValueError(f"runner_tiers tier {tier.name} needs close_after_seconds as an integer of at least "
                             f"{MIN_CLOSE_AFTER}")
        close.append(after)
    hosts = hosts if isinstance(hosts, dict) else {}
    placed, named = {}, {}
    for tier in found:
        for member in tier.members:
            entry = hosts.get(member)
            alias = entry.get("alias", member) if isinstance(entry, dict) else member
            if not isinstance(alias, str) or not alias:
                raise ValueError(f"runner_tiers tier {tier.name} lists {member}, whose hosts entry has no usable alias")
            if member in hosts:
                named[member] = alias
            if alias.lower() in placed:
                raise ValueError(f"runner_tiers tier {tier.name} lists {member}, which is the host an earlier entry "
                                 f"names as {placed[alias.lower()]}")
            placed[alias.lower()] = member
    return Settings(found, tuple(close), named)


def held(runner: dict) -> bool:
    """Whether a snapshot runner is paused by its host agent because its tier is closed."""
    pause = runner.get("pause") or {}
    return bool(runner.get("paused")) and pause.get("by") == ACTOR and pause.get("hold") == HOLD


def _span(seconds: int) -> str:
    return f"{seconds // 3600}h" if seconds >= 3600 and not seconds % 3600 else \
        f"{seconds // 60}m" if seconds >= 60 else f"{seconds}s"


def _reason(tier, queue: tuple, opened: bool) -> str:
    """`3 waiting of 10, oldest 2m of 10m`: how far the tier is from opening, for the agent's marker."""
    waiting, oldest = queue
    gate = tier.open_when
    parts = ([f"{waiting} waiting of {gate['waiting']}"] if "waiting" in gate else []) + (
        [f"oldest {_span(oldest)} of {_span(gate['oldest_wait_seconds'])}"] if "oldest_wait_seconds" in gate else [])
    # The tier's own conditions can hold while it is open to no job this runner could take.
    return ", ".join(parts) + (", none of them a job this runner can take with the tier open to it" if opened else "")


def _host_of(member: str, conf: Settings, hosts: list) -> str | None:
    """The alias of the one host a tier member names, or None when it names none or cannot say which.

    A member the collector's ``hosts`` names is that entry's alias. Otherwise a host's own name or alias
    wins over any other name a host was ever reported under, and a spelling two hosts share names neither.
    """
    if member in conf.alias:
        wanted = conf.alias[member].lower()
        found = {host["alias"] for host in hosts if host["alias"].lower() == wanted}
    else:
        wanted = member.lower()
        found = {host["alias"] for host in hosts if wanted in (host["alias"].lower(), host["name"].lower())}
        if not found:
            found = {host["alias"] for host in hosts
                     if wanted in {name.lower() for name in host.get("host_names") or ()}}
    return found.pop() if len(found) == 1 else None


def judge(conf: Settings, snapshot: dict, memory: Memory, now: int, refused: dict | None = None) -> tuple:
    """(the view the snapshot carries, the runners to hold) as of a snapshot built from a fresh, complete queue.

    The second maps each held runner to ``{"tier", "reason"}``. ``refused``
    maps a runner held for its tier to why the claims ledger would refuse its
    resume now (claims_api.resume_refusal), or which disruptive intent covers
    it (claims_api.intent_refusal). ``memory`` is updated, and its
    ``states`` say what this judgment found of every runner it can speak for:
    call this once for each such snapshot, in order.
    """
    refused = refused or {}
    if memory.judged is None or now - memory.judged > FRESH_SECONDS:
        memory.unwanted.clear()
    memory.judged = now

    # The tier of each host a tier lists, by alias. A host listed under two of its names keeps the earlier tier.
    hosts = [host for host in snapshot.get("hosts") or () if host.get("alias") and host.get("name")]
    rank, unknown = {}, [[] for _ in conf.tiers]
    for index, tier in enumerate(conf.tiers):
        for member in tier.members:
            alias = _host_of(member, conf, hosts)
            if alias is None:
                unknown[index].append(member)
            else:
                rank.setdefault(alias, index)
    lead = [tier.members[0] for tier in conf.tiers]  # one member to name each tier by (tiers.open_to)

    static = [runner for runner in snapshot.get("runners") or () if not runner.get("cloud")]
    named = {}
    for runner in static:
        named.setdefault(runner["name"], []).append(runner)
    place = {id(runner): rank.get(runner["alias"], 0) for runner in static}

    # A runner its tier hold released is not online at once: it is on its way for RETURN_SECONDS.
    seen = {runner["name"] for runner in static}
    for runner in static:
        name = runner["name"]
        if held(runner):
            memory.held.add(name)
            memory.returning.pop(name, None)
        elif name in memory.held or name in memory.returning:
            memory.held.discard(name)
            if runner["online"] or runner["paused"]:
                memory.returning.pop(name, None)
            else:
                memory.returning.setdefault(name, now)
    memory.held &= seen
    for name in memory.returning.keys() - seen:
        del memory.returning[name]

    def there(runner) -> bool:
        """Whether a job can count on this runner: in service, or coming back by the tier hold's own release."""
        if held(runner):
            # Its agent resumes it, unless a claim took its room, the unit's start conditions keep it down,
            # or the agent's last try at it failed or was put off (a masked unit, a conflict on a guarded host).
            state = runner.get("tier_hold") or {}
            return not (runner["name"] in refused or state.get("held") or state.get("deferred")
                        or state.get("state") == "error")
        if runner["online"]:
            return not runner["paused"]
        if runner.get("waiting_turn"):
            return True  # fleet.build leaves it out after TURN_SECONDS
        return runner["name"] in memory.returning and now - memory.returning[runner["name"]] <= RETURN_SECONDS

    jobs = []  # (job, the static runners that carry its labels, the tiers their hosts are in)
    for job in (snapshot.get("jobs") or {}).get("waiting") or ():
        if job.get("class") not in WAITING:
            continue
        able = [runner for name in job.get("eligible") or () for runner in named.get(name, ())]
        if able:
            jobs.append((job, able, {place[id(runner)] for runner in able}))
    queues = []
    for index in range(len(conf.tiers)):
        waits = [job.get("waited") or 0 for job, _, places in jobs
                 if index in places and job["class"] in COUNTED]
        queues.append((len(waits), max(waits, default=0)))
    own = tiers.holds(conf.tiers, queues)
    wanted = set()
    for job, able, places in jobs:
        opened = tiers.open_to(conf.tiers, own, [lead[index] for index in places])
        starved = not any(there(runner) for runner in able if place[id(runner)] in opened)
        wanted.update(runner["name"] for runner in able if starved or place[id(runner)] in opened)

    rows = tiers.judge(conf.tiers, queues, {job["job_id"]: [lead[index] for index in places]
                                            for job, _, places in jobs}, members="hosts")
    # The first tier is never closed, whether or not a job waits for it now.
    rows[0].update(open=True, reason="the first tier is always open")
    for index, row in enumerate(rows):
        row.update(close_after_seconds=conf.close_after[index] or None, unknown_hosts=unknown[index],
                   wanted=[], closing=[], pausing=[], held=[], claimed=[])
    hold, gated, states = {}, set(), {}
    for runner in sorted(static, key=lambda runner: runner["name"]):
        index, name = place[id(runner)], runner["name"]
        if len(named[name]) > 1:
            continue  # two registrations of one name: which one an agent means is not known
        tier = conf.tiers[index].name
        if not index:
            states[name] = {"state": WANTED, "tier": tier}  # the first tier is always in service
            continue
        if not runner.get("agent"):
            continue  # only a runner a host agent reports can be held; nothing is said of it until one does
        gated.add(name)
        row = rows[index]
        if name in wanted and held(runner) and name in refused:
            # Resuming it would promise its host more than it has, or bring jobs into a disruptive change: it
            # stays held until the claim is released or the intent closed.
            memory.unwanted.pop(name, None)
            hold[name] = {"tier": tier, "reason": f"wanted, but held: {refused[name]}"}
            row["claimed"].append({"runner": name, "reason": refused[name]})
        elif name in wanted:
            memory.unwanted.pop(name, None)
            row["wanted"].append(name)
            states[name] = {"state": WANTED, "tier": tier}
            continue
        else:
            since = memory.unwanted.setdefault(name, now)
            # One already held is not paused anew: it stays held while unwanted, whatever the clocks remember.
            if not held(runner) and now - since < conf.close_after[index]:
                row["closing"].append({"runner": name, "since": since, "holds_at": since + conf.close_after[index]})
                states[name] = {"state": CLOSING, "tier": tier}
                continue
            hold[name] = {"tier": tier, "reason": _reason(conf.tiers[index], queues[index], own[index])}
        states[name] = {"state": HELD, **hold[name]}
        if held(runner):
            row["held"].append(name)
        else:
            state = runner.get("tier_hold") or {}
            row["pausing"].append({"runner": name, **{key: state[key] for key in ("state", "waiting", "reason")
                                                      if isinstance(state.get(key), str)}})
    for name in memory.unwanted.keys() - gated:
        del memory.unwanted[name]
    memory.states = states
    return {"decided": now, "tiers": rows}, hold
