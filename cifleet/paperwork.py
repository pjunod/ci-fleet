"""Trusted, separately installed publisher for derivable PR bookkeeping.

No PR checkout is executed by this process. PaperworkGit runs pinned policy in
an isolated, credential-free verifier. A journal intent precedes the leased
push; uncertain writes are observed, never replaced with an unguarded push.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import time
import urllib.parse
import urllib.request

from cifleet.forgejo import Forgejo

SHA = re.compile(r"[0-9a-f]{40}\Z")


class Refused(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def identity(config, pr, run, jobs, pulls):
    """Authenticate forge metadata, never commit trailers or job log claims."""
    repo_id = config["repo_id"]
    require(pr.get("state") == "open" and not pr.get("merged"), "PR is not open")
    number = pr["number"]
    head, base = pr["head"], pr["base"]
    for side in (head, base):
        require(side.get("repo_id") == repo_id and side.get("repo", {}).get("id") == repo_id,
                "fork or wrong repository")
        require(side["repo"].get("full_name") == config["repo"], "repository name mismatch")
        require(bool(SHA.fullmatch(side.get("sha", ""))), "invalid live revision")
    ref = head["ref"]
    require(ref not in config["base_refs"] and not ref.startswith(("refs/", "train/")), "protected work ref")
    require(base["ref"] in config["base_refs"], "unsupported base")
    require(sum(p.get("state") == "open" and p.get("head", {}).get("repo_id") == repo_id
                and p.get("head", {}).get("ref") == ref for p in pulls) == 1, "shared work ref")
    require(pr["user"]["id"] in config["writer_ids"], "PR author is not an admitted writer")
    require(pr["user"]["id"] != config["bot_id"], "publisher-authored PR")
    require(run.get("repository", {}).get("id") == repo_id, "wrong run repository")
    require(run.get("event") == "pull_request" and not run.get("is_fork_pull_request")
            and not run.get("need_approval"), "unsupported run event")
    require(run.get("workflow_id") == config["workflows"][base["ref"]], "wrong workflow")
    require(run.get("commit_sha") == head["sha"], "run is stale")
    payload = run.get("event_payload")
    payload = json.loads(payload) if isinstance(payload, str) else payload
    require(isinstance(payload, dict), "missing event identity")
    event_pr = payload.get("pull_request", {})
    require(payload.get("number") == number and event_pr.get("number") == number
            and event_pr.get("id") == pr["id"], "wrong PR event")
    require(payload.get("repository", {}).get("id") == repo_id, "wrong event repository")
    actor = run.get("trigger_user", {}).get("id")
    require(actor in config["writer_ids"] and actor != config["bot_id"], "unadmitted trigger actor")
    require(payload.get("sender", {}).get("id") == actor, "event sender mismatch")
    for key in ("head", "base"):
        require(event_pr.get(key, {}).get("repo_id") == repo_id, "event fork")
        require(event_pr[key].get("ref") == pr[key]["ref"], "event ref mismatch")
    require(event_pr["head"].get("sha") == head["sha"], "event head mismatch")
    old_base = event_pr["base"].get("sha", "")
    require(bool(SHA.fullmatch(old_base)), "invalid event base")
    root_jobs = [j for j in jobs if j.get("name") == "paperwork" and not j.get("needs")]
    require(len(root_jobs) == 1 and root_jobs[0].get("status") == "failure"
            and root_jobs[0].get("run_id") == run["id"], "no unique failed paperwork job")
    return dict(pr=number, head=head["sha"], ref=ref, base_ref=base["ref"],
                base=old_base, target=base["sha"], run=run["id"], actor=actor)


class API:
    def __init__(self, forge):
        self.forge = forge

    def get(self, suffix, **params):
        return self.forge.get(self.forge.repo_path(suffix), **params)

    def pulls(self):
        rows = []
        for page in range(1, 21):
            batch = self.get("/pulls", state="open", page=page, limit=50)
            require(isinstance(batch, list), "invalid pull listing")
            rows.extend(batch)
            if len(batch) < 50:
                return rows
        raise Refused("pull listing incomplete; cannot exclude shared refs")

    def runs(self, head=None):
        # Discovery is bounded; exact-head observation must be complete.
        rows = []
        for page in range(1, 21 if head else 2):
            params = dict(page=page, limit=50)
            if head:
                params["head_sha"] = head
            batch = self.get("/actions/runs", **params)
            if isinstance(batch, dict):
                batch = batch.get("workflow_runs", [])
            require(isinstance(batch, list), "invalid run listing")
            if head:
                require(all(row.get("commit_sha") == head for row in batch), "forge ignored exact-head filter")
            rows.extend(batch)
            if len(batch) < 50 or not head:
                return rows
        raise Refused("replacement run listing incomplete")

    def pr(self, number):
        return self.get(f"/pulls/{int(number)}")

    def run(self, number):
        return self.get(f"/actions/runs/{int(number)}")

    def jobs(self, number):
        return self.get(f"/actions/runs/{int(number)}/jobs")


class Publisher:
    def __init__(self, config, api, git, journal):
        self.config, self.api, self.git = config, api, git
        self.path = Path(journal)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {"version": 1, "heads": {}}
        require(self.data.get("version") == 1 and isinstance(self.data.get("heads"), dict), "invalid journal")

    def save(self):
        pending = self.path.with_suffix(".new")
        with open(pending, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            json.dump(self.data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, self.path)
        descriptor = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def key(self, number, head):
        return f"{self.config['repo_id']}:{number}:{head}"

    def observe(self, entry):
        """Recover after an uncertain response using recorded exact identity."""
        live = self.api.pr(entry["pr"])
        remote = self.git.remote_head(entry["ref"])
        if remote == entry["commit"] and live["head"]["sha"] == entry["commit"]:
            entry["state"] = "published"
            # A native replacement run is separate evidence from a successful push.
            matches = set()
            for brief in self.api.runs(entry["commit"]):
                run = self.api.run(brief["id"])
                if run.get("commit_sha") != entry["commit"]:
                    continue
                try:
                    payload = json.loads(run["event_payload"])
                    observed = payload["pull_request"]
                    valid = (run.get("event") == "pull_request"
                             and run.get("repository", {}).get("id") == self.config["repo_id"]
                             and run.get("trigger_user", {}).get("id") == self.config["bot_id"]
                             and payload.get("sender", {}).get("id") == self.config["bot_id"]
                             and run.get("workflow_id") == self.config["workflows"][entry["base_ref"]]
                             and payload.get("number") == entry["pr"]
                             and observed.get("number") == entry["pr"]
                             and observed["head"]["sha"] == entry["commit"]
                             and observed["head"].get("ref") == entry["ref"]
                             and observed["base"].get("ref") == entry["base_ref"]
                             and observed["head"].get("repo_id") == self.config["repo_id"])
                except (KeyError, TypeError, ValueError):
                    valid = False
                if valid:
                    matches.add(run["id"])
            if len(matches) == 1:
                entry.update(state="observed", replacement_run=next(iter(matches)))
            elif len(matches) > 1:
                entry.update(state="duplicate", replacement_runs=sorted(matches),
                             attention="multiple native replacement runs; inspect before accepting canary")
            if live["base"]["ref"] != entry["base_ref"] or live["base"]["sha"] != entry["target"]:
                entry["attention"] = "base advanced during publication; replacement paperwork must recheck it"
        elif remote != entry["head"] or live["head"]["sha"] != entry["head"]:
            entry.update(state="stale", attention="work ref moved; no further push")
        self.save()
        return remote

    def step(self):
        # The caller serializes steps across processes with a durable flock.
        pulls = self.api.pulls()
        published = {entry.get("commit") for entry in self.data["heads"].values()}
        for entry in list(self.data["heads"].values()):
            if entry["state"] == "planned" and entry.get("policy") != self.config["policy_sha"]:
                entry.update(state="revoked", attention="approved policy changed; old intent will not publish")
                self.save()
            elif entry["state"] in ("planned", "published", "observed", "duplicate"):
                self.observe(entry)
        runs = self.api.runs()
        results = []
        for pr in pulls:
            if pr["head"]["sha"] in published:
                continue  # own output never loops, independent of message/author claims
            key = self.key(pr["number"], pr["head"]["sha"])
            prior = self.data["heads"].get(key)
            candidates = sorted((r for r in runs if r.get("commit_sha") == pr["head"]["sha"]
                                 and r.get("event") == "pull_request"
                                 and r.get("workflow_id") == self.config["workflows"].get(pr["base"]["ref"])),
                                key=lambda r: r["id"], reverse=True)
            if not candidates:
                continue
            context = dict(target=pr["base"]["sha"], base_ref=pr["base"]["ref"],
                           policy=self.config["policy_sha"], run=candidates[0]["id"])
            if prior and prior["state"] != "planned":
                if prior["state"] in ("published", "observed", "duplicate"):
                    continue
                if all(prior.get(k) == v for k, v in context.items()):
                    continue
                prior = None  # target, policy or run changed: derive independently
            try:
                run = self.api.run(candidates[0]["id"])
                jobs = self.api.jobs(run["id"])
                if not any(j.get("name") == "paperwork" and j.get("status") == "failure" for j in jobs):
                    continue  # waiting/success/skipped is not a terminal refusal
                current = identity(self.config, pr, run, jobs, pulls)
                if prior:
                    require(prior.get("policy") == self.config["policy_sha"], "planned policy was revoked")
                    require(all(prior.get(k) == v for k, v in current.items()), "planned identity changed")
                    entry = prior
                else:
                    self.git.fetch([current["head"], current["base"], current["target"], self.config["policy_sha"]])
                    changes = self.git.plan(current["head"], current["base"], current["target"])
                    require(bool(changes), "no supported derivable edits")
                    commit, tree = self.git.commit(current["head"], changes,
                        "chore(paperwork): apply independently derived bookkeeping fixes\n\n"
                        f"Paperwork-Source: {current['head']}\nPaperwork-Run: {current['run']}\n")
                    entry = dict(current, state="planned", commit=commit, tree=tree,
                                 policy=self.config["policy_sha"], paths=sorted(changes))
                    self.data["heads"][key] = entry
                    self.save()  # intent and exact commit exist before any branch write
                fresh = self.api.pr(pr["number"])
                check = identity(self.config, fresh, run, self.api.jobs(run["id"]), self.api.pulls())
                require(check == current, "PR/base moved while computing fix")
                require(self.git.remote_head(entry["ref"]) == entry["head"], "remote head moved")
                self.git.push(entry["commit"], entry["ref"], entry["head"])
                self.observe(entry)
                results.append(dict(pr=pr["number"], state=entry["state"]))
            except Refused as error:
                intent = self.data["heads"].get(key)
                if intent and intent.get("commit") and intent.get("tree"):
                    if intent.get("state") == "planned":
                        intent["state"] = "stale"
                    intent["attention"] = str(error)
                else:
                    self.data["heads"][key] = dict(pr=pr["number"], head=pr["head"]["sha"],
                                                  state="refused", reason=str(error), **context)
                self.save()
                results.append(dict(pr=pr["number"], state=self.data["heads"][key]["state"], reason=str(error)))
        return results


def load_config(path):
    config = json.loads(Path(path).read_text())
    for name in ("repo_id", "bot_id"):
        require(type(config.get(name)) is int and config[name] > 0, f"configure {name}")
    require(bool(SHA.fullmatch(config.get("policy_sha", ""))), "pin the approved policy SHA")
    require(isinstance(config.get("writer_ids"), list) and config["writer_ids"]
            and all(type(i) is int and i > 0 for i in config["writer_ids"]), "configure admitted writer IDs")
    require(config["bot_id"] not in config["writer_ids"], "publisher must be a separate account")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", config.get("repo", "")), "invalid repository")
    require(config.get("base_refs") == ["main"], "only main-bound publishing is supported")
    require(config.get("workflows") == {"main": "main-fast-lane.yml"}, "unsupported workflow mapping")
    url = urllib.parse.urlsplit(config["forge_url"])
    require(url.scheme in ("http", "https") and url.hostname and not url.username and not url.password
            and not url.query and not url.fragment and not url.path.rstrip("/"), "invalid forge origin")
    return config


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never forward the publisher credential to another endpoint


def command(argv):
    parser = argparse.ArgumentParser(prog="ci-fleet paperwork")
    parser.add_argument("action", choices=("serve", "once", "status", "check"))
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    state = Path(os.path.expandvars(os.path.expanduser(config["state_dir"])))
    journal = state / "publisher.json"
    if args.action == "status":
        print(journal.read_text() if journal.exists() else '{"version":1,"heads":{}}')
        return 0
    from cifleet.paperwork_git import Git
    if args.action == "check":
        Git.check_sandbox()
        print("configuration and isolation dependency valid; no API/git writes performed")
        return 0
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(state.stat().st_mode & 0o077 == 0, "publisher state must be private (mode700)")
    token_path = Path(os.path.expandvars(os.path.expanduser(config["token_file"])))
    require(token_path.stat().st_mode & 0o077 == 0, "publisher token must be private (mode600)")
    token = token_path.read_text().strip()
    forge = Forgejo(config["forge_url"], config["repo"], token,
                    opener=urllib.request.build_opener(NoRedirect()).open)
    require(forge.get("/user").get("id") == config["bot_id"], "wrong publisher account")
    api = API(forge)
    require(api.get("").get("id") == config["repo_id"], "wrong configured repository")
    with (state / "publisher.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        git = Git(state / "objects.git", config["forge_url"].rstrip("/") + f"/{config['repo']}.git",
                  token, config["policy_sha"], state / "verify")
        publisher = Publisher(config, api, git, journal)
        while True:
            try:
                print(json.dumps(publisher.step()), flush=True)
            except Exception as error:
                # No HTTP response, credential, PR log or verifier output is printed.
                print(json.dumps({"state": "attention", "error": type(error).__name__}), flush=True)
                if args.action == "once":
                    return 1
            if args.action == "once":
                return 0
            time.sleep(max(30, min(int(config.get("poll_seconds", 60)), 300)))
