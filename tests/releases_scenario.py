"""Four mobile apps for the renderings morning: one with changes waiting, one whose Android upload failed,
one up to date that is released by its own process, and one the signing Mac has no record of."""
from __future__ import annotations

from datetime import datetime, timezone

CONFIG = {"apps": [
    {"id": "cinema", "name": "Cinema", "repo": "acme/api", "workflow": "mobile.yml", "workflow_name": "mobile",
     "platforms": ["ios", "tvos", "android"], "cadence": "Every 6 hours if changed",
     "schedule": {"minute": 41, "hours": 6}, "inputs": ["platforms", "rebuild"], "pauses": ["automatic", "external"]},
    {"id": "fleet", "name": "Fleet", "repo": "acme/website", "workflow": "mobile.yml", "workflow_name": "mobile",
     "platforms": ["ios", "android"], "cadence": "On each merge to its app", "inputs": ["platforms"], "pauses": ["automatic"]},
    {"id": "curator", "name": "Curator", "platforms": ["ios", "android"], "cadence": "When its build number is raised",
     "blocked": "Raise its build number in a pull request to build it.", "pauses": ["external"]},
    {"id": "link", "name": "Link", "platforms": ["ios", "android"], "cadence": "By hand",
     "blocked": "Its release process is not connected."}]}


def sha(n: int) -> str:
    return f"{n:040x}"


def report(now: int) -> dict:
    """What the signing Mac's reporter sends (cifleet/release_reporter.py)."""
    def change(repo, pr, title, ago, *platforms):
        return {"sha": sha(pr), "pr": pr, "title": title, "at": now - ago, "platforms": list(platforms),
                "url": f"http://forge:3000/acme/{repo}/pulls/{pr}"}

    def upload(version, build, commit, ago):
        return {"version": version, "build": build, "commit": sha(commit), "at": now - ago}

    def build(number, version, commit, ago, platforms, *changes):
        return {"build": number, "version": version, "commit": sha(commit), "at": now - ago, "platforms": platforms,
                "changes": list(changes)}

    apple, every = ("ios", "tvos"), ("ios", "tvos", "android")
    return {"apps": [
        {"id": "cinema", "head": sha(2134),
         "platforms": {"ios": upload("0.12.0", 2841, 2840, 29400), "tvos": upload("0.12.0", 2841, 2840, 29280),
                       "android": upload("0.12.0", 2848, 3087, 15300)},
         "waiting": [change("api", 2134, "Tell clients how long a prepared successor will be kept", 2700, *every),
                     change("api", 3107, "Tell Android the window shows HDR while an HDR picture plays", 3600, "android"),
                     change("api", 3104, "Keep an item recovery alive after it attaches a replacement", 8900, *apple)],
         "builds": [build(2848, "0.12.0", 3087, 15300, {"android": 2845},
                          change("api", 3087, "Tell the server when a prepared switch is on screen", 16200, "android")),
                    build(2845, "0.12.0", 3101, 21900, {"android": 2841},
                          change("api", 3101, "Count the frame-drop suggestion among the quality lists", 22800, "android")),
                    build(2841, "0.12.0", 2840, 29280, {"ios": 2840, "tvos": 2840, "android": 2840}),
                    build(2840, "0.12.0", 2839, 31200, {"ios": None, "tvos": None, "android": None})]},
        {"id": "fleet", "head": sha(911),
         "platforms": {"ios": upload("1.4.0", 58, 911, 5200), "android": upload("1.4.0", 57, 902, 90000)},
         "waiting": [change("website", 911, "Show a cancelled run once", 6100, "android")],
         "builds": [build(58, "1.4.0", 911, 5200, {"ios": 57}, change("website", 911, "Show a cancelled run once", 6100, "ios")),
                    build(57, "1.4.0", 902, 90000, {"ios": None, "android": None})]},
        {"id": "curator", "head": sha(53),
         "platforms": {"ios": upload("0.29.0", 53, 53, 180000), "android": upload("0.29.0", 53, 53, 179000)}, "waiting": [],
         "builds": [build(53, "0.29.0", 53, 179000, {"ios": None, "android": None})]},
        {"id": "link", "head": sha(7), "platforms": {}, "waiting": [], "builds": []}],
        "testers": {"checked": now - 420, "problems": [], "rows": [
            {"app": "cinema", "platform": "ios", "build": 2841, "state": "external"},
            {"app": "cinema", "platform": "tvos", "build": 2841, "state": "review"},
            {"app": "curator", "platform": "ios", "build": 53, "state": "external"}]},
        "pauses": {}}


class Forge:
    """The forge as the releases code reads it: Fleet's last run failed at its Android upload."""
    token = "read"

    def __init__(self, now: int, clock=None):
        self.clock = clock or (lambda: now)
        stamp = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc).isoformat()
        self.runs = {
            "acme/api": [self._run(9001, "success", stamp(15900), stamp(15300))],
            "acme/website": [self._run(9002, "failure", stamp(5900), stamp(5100))]}

    @staticmethod
    def _run(run_id, status, started, stopped):
        return {"id": run_id, "index_in_repo": run_id - 8000, "status": status, "event": "push", "created": started,
                "started": started, "stopped": stopped, "html_url": f"http://forge:3000/runs/{run_id}"}

    def dispatch(self, _workflow, _inputs, _token, repo):
        self.runs[repo].insert(0, self._run(9100, "waiting", datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(), None))
        return 9100

    def cancel_run(self, run_id, token, repo=None):
        """True when the run is one of these; the fleet scenario answers for the others."""
        found = [run for run in self.runs.get(repo, []) if run["id"] == run_id]
        for run in found:
            run["status"] = "cancelled"
        return bool(found)

    def run(self, run_id, repo):
        return next(run for run in self.runs[repo] if run["id"] == run_id)

    def repo_path(self, suffix, repo):
        return repo

    def get(self, repo, **_):
        return {"workflow_runs": self.runs[repo]}

    def head(self, _ref, repo):
        return sha(2134 if repo == "acme/api" else 911)

    def combined_status(self, _repo, _sha):
        return {"statuses": [{"context": "ci / tests (push)", "status": "success"}]}

    def run_jobs(self, _run_id, _repo):
        return [{"id": 1, "status": "failure"}]

    def job_log(self, _job, _repo, *, limit):
        return "Google Play refused the upload: sign-in expired (error 401)\n", False


def seed(collector, now: int) -> None:
    collector.releases.accept(report(now))
    releases_forge, fleet_cancel = Forge(now, collector.clock), collector.forge.cancel_run
    for name in ("dispatch", "run", "repo_path", "get", "head", "combined_status", "run_jobs", "job_log"):
        setattr(collector.forge, name, getattr(releases_forge, name))
    collector.forge.cancel_run = lambda run_id, token, repo=None: (
        releases_forge.cancel_run(run_id, token, repo) or fleet_cancel(run_id, token, repo))
    collector.releases.observe(collector.forge, now)
