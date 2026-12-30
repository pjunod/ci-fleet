"""Build the overflow AMI unattended, and let host3 adopt it (docs/OPERATIONS.md, "Building the AMI").

Two commands, two hosts, two IAM users, so neither host alone can launch a crafted template version:

- `build` runs in a container on host4 with the plurx-overflow-ami-builder key
  (deploy/overflow/builder/builder-policy.json). It hashes the `deploy/overflow/vm` tree baked into its
  container image; when no fresh image carries that hash (or the newest is older than `max_age_days`) it
  launches a build instance from Canonical's Ubuntu 24.04, waits for `AMI-BUILD-OK` on the console, images
  it, terminates it, and adds one template version per zone that changes only the image. Then it retires
  old images conservatively, because it cannot read host3's pins: only images older than `retire_after_days`,
  outside the newest `keep_images`, run by no fleet VM, and older than an image a fleet VM has run for
  `settled_s`. If that ever removes an image host3 still pins, launches fail and the adopter takes the next
  build (it accepts any newer image once the current one is gone), and the builder rebuilds weekly.
- `adopt` runs on host3 with the scaler's key. It pulls the template versions from AWS and moves
  overflow.json to new versions only when each one equals its pinned version in everything but the image,
  every zone gets the same image, and that image is this account's, tagged, available and newer. It then
  waits: the first new VM that prepares confirms the image; two that end without preparing revert to the
  previous versions and reject the image. Its state lives in its own root-owned directory.

Standard library only, like the scaler. EC2 replies are XML; only the fields used here are read.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import fcntl
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from cifleet.overflow_aws import TAG_KEY, AwsError, _strip, _text

CANONICAL = "099720109477"
UBUNTU_NAME = "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"
TREE_TAG = "plurx-overflow-vm-tree"
COMMIT_TAG = "plurx-overflow-commit"
BUILD_TAG = "plurx-overflow-image-build"  # not plurx-overflow: the scaler and the guard never see a build VM
BUILD_NAME = "plurx-overflow-ami-build-"  # the builder policy keys every instance action on this Name prefix
USERDATA_LIMIT = 16 * 1024  # EC2's limit on raw user-data


# -- EC2 replies ---------------------------------------------------------------

def to_data(element: ET.Element):
    """An EC2 XML subtree as plain data: leaves are text, `item` children a list, others a dict."""
    children = list(element)
    if not children:
        return (element.text or "").strip()
    if all(child.tag == "item" for child in children):
        return [to_data(child) for child in children]
    return {child.tag: to_data(child) for child in children}


def parse_versions(xml: bytes) -> list[dict]:
    """DescribeLaunchTemplateVersions → [{number, description, data}], data as `to_data` gives it."""
    root = _strip(ET.fromstring(xml))
    out = []
    for item in root.findall("launchTemplateVersionSet/item"):
        data = item.find("launchTemplateData")
        out.append({"number": int(_text(item, "versionNumber", "0")), "description": _text(item, "versionDescription"),
                    "data": to_data(data) if data is not None else {}})
    return out


def parse_images(xml: bytes) -> list[dict]:
    root = _strip(ET.fromstring(xml))
    out = []
    for item in root.findall("imagesSet/item"):
        tags = {_text(tag, "key"): _text(tag, "value") for tag in item.findall("tagSet/item")}
        snapshots = [_text(m, "ebs/snapshotId") for m in item.findall("blockDeviceMapping/item")
                     if _text(m, "ebs/snapshotId")]
        out.append({"id": _text(item, "imageId"), "state": _text(item, "imageState"),
                    "created": _text(item, "creationDate"), "owner": _text(item, "imageOwnerId"),
                    "name": _text(item, "name"), "tags": tags, "snapshots": snapshots})
    return out


def parse_instance_images(xml: bytes) -> list[dict]:
    """DescribeInstances → [{id, state, image, name, launched}]."""
    root = _strip(ET.fromstring(xml))
    out = []
    for item in root.iter("item"):
        if item.find("instanceId") is None or item.find("instanceState") is None:
            continue
        tags = {_text(tag, "key"): _text(tag, "value") for tag in item.findall("tagSet/item")}
        out.append({"id": _text(item, "instanceId"), "state": _text(item, "instanceState/name"),
                    "image": _text(item, "imageId"), "name": tags.get("Name", ""),
                    "launched": _text(item, "launchTime")})
    return out


def parse_console(xml: bytes) -> str:
    text = _text(_strip(ET.fromstring(xml)), "output")
    return base64.b64decode(text).decode("utf-8", "replace") if text else ""


def subnet_of(data: dict) -> str:
    interfaces = data.get("networkInterfaceSet") or []
    return interfaces[0].get("subnetId", "") if interfaces and isinstance(interfaces[0], dict) else ""


def without_image(data: dict) -> dict:
    return {key: value for key, value in data.items() if key != "imageId"}


def images(ec2, **params) -> list[dict]:
    return parse_images(ec2.call("DescribeImages", params))


def own_images(ec2) -> list[dict]:
    """This account's overflow images, newest first."""
    rows = images(ec2, **{"Owner.1": "self", "Filter.1.Name": f"tag:{TAG_KEY}", "Filter.1.Value.1": "1"})
    return sorted(rows, key=lambda row: row["created"], reverse=True)


def versions(ec2, template: str) -> list[dict]:
    rows, token = [], None
    while True:
        params = {"LaunchTemplateId": template, "MaxResults": "200", **({"NextToken": token} if token else {})}
        reply = ec2.call("DescribeLaunchTemplateVersions", params)
        rows += parse_versions(reply)
        token = _text(_strip(ET.fromstring(reply)), "nextToken")
        if not token:
            return rows


def image_or_none(ec2, image: str) -> dict | None:
    """One image by id, or None once it is deregistered (EC2 then fails the whole call)."""
    try:
        rows = images(ec2, **{"ImageId.1": image})
    except AwsError as error:
        if error.code.startswith("InvalidAMIID"):
            return None
        raise
    return rows[0] if rows else None


# -- the build -------------------------------------------------------------------

def tree_hash(vm_dir: Path) -> str:
    """Content hash of the vm/ tree: names, the executable bit and bytes, in a stable order."""
    digest = hashlib.sha256()
    for path in sorted(p for p in vm_dir.rglob("*") if p.is_file()):
        executable = "x" if path.stat().st_mode & 0o111 else "-"
        digest.update(f"{path.relative_to(vm_dir).as_posix()}\0{executable}\0".encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def vm_tarball(vm_dir: Path) -> bytes:
    """vm/ as a deterministic gzip tarball, root-owned, so the same tree gives the same bytes."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(vm_dir.rglob("*")):
            info = tar.gettarinfo(str(path), arcname="vm/" + path.relative_to(vm_dir).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = 0
            info.mode = 0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644
            if path.is_file():
                with path.open("rb") as handle:
                    tar.addfile(info, handle)
            else:
                tar.addfile(info)
    return gzip.compress(raw.getvalue(), mtime=0)


def user_data(vm_dir: Path, *, runner_sha256: str, scaler_pubkey: str, mirror: str) -> str:
    """The build instance's boot script: unpack vm/, run ami-build.sh, report on the console, power off."""
    payload = base64.b64encode(vm_tarball(vm_dir)).decode()
    for value in (runner_sha256, scaler_pubkey, mirror):
        if "'" in value or "\n" in value:
            raise ValueError("builder inputs may not contain quotes or newlines")
    script = f"""#!/bin/bash
set -uxo pipefail
mkdir -p /opt/overflow && cd /opt/overflow
echo '{payload}' | base64 -d | tar -xz
if RUNNER_SHA256='{runner_sha256}' SCALER_PUBKEY='{scaler_pubkey}' MIRROR='{mirror}' bash vm/ami-build.sh > /dev/console 2>&1; then
  echo "AMI-BUILD-OK" > /dev/console
else
  echo "AMI-BUILD-FAILED" > /dev/console
fi
rm -rf /opt/overflow
sync; shutdown -h now
"""
    if len(script.encode()) > USERDATA_LIMIT:
        raise ValueError(f"user-data is {len(script.encode())} bytes, over EC2's {USERDATA_LIMIT}")
    return script


@dataclass(frozen=True)
class BuilderConfig:
    region: str
    launch_template_id: str
    subnet: str
    security_group: str
    runner_sha256: str
    scaler_pubkey: str
    mirror: str
    instance_type: str = "m7a.large"
    volume_gb: int = 16
    max_age_days: float = 7.0
    keep_images: int = 4
    retire_after_days: float = 45.0
    source_dir: str = "/app"  # holds deploy/overflow/vm and COMMIT, baked into the container image
    state_dir: str = "/state"
    build_timeout_s: int = 25 * 60
    image_timeout_s: int = 45 * 60
    # A fleet VM running this long has prepared (the scaler ends one that does not within its 15 min deadline).
    settled_s: int = 30 * 60

    @classmethod
    def load(cls, path: str) -> "BuilderConfig":
        raw = json.loads(Path(path).read_text())
        unknown = sorted(set(raw) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"unknown builder config keys: {unknown}")
        config = cls(**raw)
        if config.keep_images < 2 or config.retire_after_days < 14:
            raise ValueError("keep_images >= 2 and retire_after_days >= 14: the adopter falls back to older images")
        return config

    @property
    def vm_dir(self) -> Path:
        return Path(self.source_dir) / "deploy" / "overflow" / "vm"

    @property
    def commit(self) -> str:
        path = Path(self.source_dir) / "COMMIT"
        return path.read_text().strip() if path.exists() else "unknown"


def epoch(stamp: str) -> float:
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def iso_age_days(created: str, now: float) -> float:
    return (now - epoch(created)) / 86400


class Builder:
    def __init__(self, config: BuilderConfig, ec2, *, clock=time.time, sleep=time.sleep, log=print):
        self.config, self.ec2, self.clock, self.sleep, self.log = config, ec2, clock, sleep, log

    def run(self, *, force: bool = False) -> dict:
        tree = tree_hash(self.config.vm_dir)
        mine = own_images(self.ec2)
        fresh = [image for image in mine if image["tags"].get(TREE_TAG) == tree and image["state"] == "available"
                 and iso_age_days(image["created"], self.clock()) < self.config.max_age_days]
        if fresh and not force:
            image = fresh[0]["id"]
            self.log(f"image {image} already holds vm tree {tree[:12]}")
        else:
            image = self.build(tree)
            mine = own_images(self.ec2)
        added = self.ensure_versions(image, tree)
        retired = self.retire(mine)
        return {"image": image, "tree": tree, "versions_added": added, "retired": retired}

    def build_in_progress(self) -> list[dict]:
        rows = parse_instance_images(self.ec2.call("DescribeInstances", {
            "Filter.1.Name": f"tag:{BUILD_TAG}", "Filter.1.Value.1": "1",
            "Filter.2.Name": "instance-state-name", "Filter.2.Value.1": "pending", "Filter.2.Value.2": "running",
            "Filter.2.Value.3": "stopping", "Filter.2.Value.4": "stopped"}))
        return [row for row in rows if row["name"].startswith(BUILD_NAME)]

    def base_image(self) -> str:
        rows = images(self.ec2, **{"Owner.1": CANONICAL, "Filter.1.Name": "name", "Filter.1.Value.1": UBUNTU_NAME,
                                   "Filter.2.Name": "state", "Filter.2.Value.1": "available",
                                   "Filter.3.Name": "architecture", "Filter.3.Value.1": "x86_64"})
        if not rows:
            raise RuntimeError("no Canonical Ubuntu 24.04 amd64 image found")
        return max(rows, key=lambda row: row["created"])["id"]

    def build(self, tree: str) -> str:
        stale_after = self.config.build_timeout_s + self.config.image_timeout_s + 600
        busy = []
        for row in self.build_in_progress():
            if row["launched"] and self.clock() - epoch(row["launched"]) > stale_after:
                self.log(f"terminating stale build instance {row['id']} (a build that was killed)")
                self.ec2.call("TerminateInstances", {"InstanceId.1": row["id"]})
            else:
                busy.append(row["id"])
        if busy:
            raise RuntimeError(f"another build instance exists ({', '.join(busy)}); not starting one")
        config = self.config
        stamp = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc).strftime("%Y%m%d-%H%M")
        script = user_data(config.vm_dir, runner_sha256=config.runner_sha256, scaler_pubkey=config.scaler_pubkey,
                           mirror=config.mirror)
        base = self.base_image()
        reply = self.ec2.call("RunInstances", {
            "ImageId": base, "InstanceType": config.instance_type, "MinCount": "1", "MaxCount": "1",
            "NetworkInterface.1.DeviceIndex": "0", "NetworkInterface.1.SubnetId": config.subnet,
            "NetworkInterface.1.SecurityGroupId.1": config.security_group,
            "NetworkInterface.1.AssociatePublicIpAddress": "true", "NetworkInterface.1.DeleteOnTermination": "true",
            "BlockDeviceMapping.1.DeviceName": "/dev/sda1", "BlockDeviceMapping.1.Ebs.VolumeSize": str(config.volume_gb),
            "BlockDeviceMapping.1.Ebs.VolumeType": "gp3", "BlockDeviceMapping.1.Ebs.Encrypted": "true",
            "BlockDeviceMapping.1.Ebs.DeleteOnTermination": "true",
            "InstanceInitiatedShutdownBehavior": "stop",
            "UserData": base64.b64encode(script.encode()).decode(),
            "TagSpecification.1.ResourceType": "instance",
            "TagSpecification.1.Tag.1.Key": "Name", "TagSpecification.1.Tag.1.Value": BUILD_NAME + stamp,
            "TagSpecification.1.Tag.2.Key": BUILD_TAG, "TagSpecification.1.Tag.2.Value": "1"})
        rows = parse_instance_images(reply)
        if len(rows) != 1:
            raise RuntimeError(f"RunInstances returned {len(rows)} instances")
        instance = rows[0]["id"]
        self.log(f"build instance {instance} from {base}, vm tree {tree[:12]}")
        try:
            self.wait_stopped(instance)
            console = self.wait_console(instance)
            Path(config.state_dir, f"build-{stamp}-console.txt").write_text(console)
            if "AMI-BUILD-OK" not in console:
                raise RuntimeError(f"build failed: no AMI-BUILD-OK on {instance}'s console (build-{stamp}-console.txt)")
            image = _text(_strip(ET.fromstring(self.ec2.call("CreateImage", {
                "InstanceId": instance, "Name": f"plurx-overflow-{stamp}",
                "Description": f"plurx AWS overflow runner, ci-fleet {config.commit}, vm tree {tree[:12]}",
                "TagSpecification.1.ResourceType": "image",
                "TagSpecification.1.Tag.1.Key": TAG_KEY, "TagSpecification.1.Tag.1.Value": "1",
                "TagSpecification.1.Tag.2.Key": TREE_TAG, "TagSpecification.1.Tag.2.Value": tree,
                "TagSpecification.1.Tag.3.Key": COMMIT_TAG, "TagSpecification.1.Tag.3.Value": config.commit,
                "TagSpecification.2.ResourceType": "snapshot",
                "TagSpecification.2.Tag.1.Key": TAG_KEY, "TagSpecification.2.Tag.1.Value": "1"}))), "imageId")
            if not image:
                raise RuntimeError("CreateImage returned no image id")
            self.wait_image(image)
            self.log(f"image {image} available")
            return image
        finally:
            self.ec2.call("TerminateInstances", {"InstanceId.1": instance})

    def wait_stopped(self, instance: str) -> None:
        deadline = self.clock() + self.config.build_timeout_s
        while True:
            rows = parse_instance_images(self.ec2.call("DescribeInstances", {"InstanceId.1": instance}))
            state = rows[0]["state"] if rows else "missing"
            if state == "stopped":
                return
            if state in ("terminated", "shutting-down", "missing") or self.clock() > deadline:
                raise RuntimeError(f"build instance {instance} is {state}, not stopped")
            self.sleep(15)

    def wait_console(self, instance: str) -> str:
        deadline = self.clock() + 15 * 60  # the console log lags the power-off by a minute or two
        while True:
            console = parse_console(self.ec2.call("GetConsoleOutput", {"InstanceId": instance, "Latest": "true"}))
            if "AMI-BUILD-OK" in console or "AMI-BUILD-FAILED" in console or self.clock() > deadline:
                return console
            self.sleep(15)

    def wait_image(self, image: str) -> None:
        deadline = self.clock() + self.config.image_timeout_s
        while True:
            row = image_or_none(self.ec2, image)
            state = row["state"] if row else "missing"
            if state == "available":
                return
            if state in ("failed", "invalid", "deregistered", "error") or self.clock() > deadline:
                raise RuntimeError(f"image {image} is {state}, not available")
            self.sleep(30)

    def ensure_versions(self, image: str, tree: str) -> list[int]:
        """One version per zone (subnet) carrying `image`, cloned from that zone's newest version."""
        rows = versions(self.ec2, self.config.launch_template_id)
        newest: dict[str, dict] = {}
        for row in rows:
            subnet = subnet_of(row["data"])
            if subnet and (subnet not in newest or row["number"] > newest[subnet]["number"]):
                newest[subnet] = row
        added = []
        for subnet, row in sorted(newest.items()):
            if any(r["data"].get("imageId") == image and subnet_of(r["data"]) == subnet for r in rows):
                continue
            reply = self.ec2.call("CreateLaunchTemplateVersion", {
                "LaunchTemplateId": self.config.launch_template_id, "SourceVersion": str(row["number"]),
                "VersionDescription": f"ci-fleet {self.config.commit} vm {tree[:12]}, {subnet}",
                "LaunchTemplateData.ImageId": image})
            number = int(_text(_strip(ET.fromstring(reply)), "launchTemplateVersion/versionNumber", "0"))
            self.log(f"template version {number} ({subnet}) from {row['number']} with {image}")
            added.append(number)
        return added

    def retire(self, mine: list[dict]) -> list[str]:
        """Deregister old images, conservatively (module docstring): the builder cannot read host3's pins.

        A VM up for `settled_s` normally prepared (the scaler ends one that misses its 15 min deadline), so
        nothing much older than its image should still be pinned; the age floor and `keep_images` cover the
        cases where that inference fails (the scaler was down, or someone rolled back by hand).
        """
        fleet = parse_instance_images(self.ec2.call("DescribeInstances", {
            "Filter.1.Name": f"tag:{TAG_KEY}", "Filter.1.Value.1": "1",
            "Filter.2.Name": "tag:aws:ec2launchtemplate:id", "Filter.2.Value.1": self.config.launch_template_id}))
        in_use = {row["image"] for row in fleet if row["state"] != "terminated"}
        settled = {row["image"] for row in fleet if row["state"] == "running" and row["launched"]
                   and self.clock() - epoch(row["launched"]) >= self.config.settled_s}
        confirmed = [image["created"] for image in mine if image["id"] in settled]
        if not confirmed:
            return []
        line = max(confirmed)
        retired = []
        for image in mine[self.config.keep_images:]:
            if (image["id"] in in_use or image["created"] >= line
                    or iso_age_days(image["created"], self.clock()) < self.config.retire_after_days):
                continue
            self.ec2.call("DeregisterImage", {"ImageId": image["id"]})
            for snapshot in image["snapshots"]:
                try:
                    self.ec2.call("DeleteSnapshot", {"SnapshotId": snapshot})
                except AwsError as error:  # an untagged snapshot from an early image: leave it
                    self.log(f"kept snapshot {snapshot}: {error.code}")
            self.log(f"retired {image['id']} ({image['name']})")
            retired.append(image["id"])
        return retired


# -- adoption on host3 -----------------------------------------------------------

@dataclass
class Adoption:
    versions: list[str]
    image: str


def candidate(ec2, template: str, pinned: list[str], rejected: set[str]) -> Adoption | None:
    """Newer versions that equal the pinned ones in all but the image, one per pinned version, same image."""
    rows = versions(ec2, template)
    by_number = {row["number"]: row for row in rows}
    if not pinned or any(not v.isdecimal() or int(v) not in by_number for v in pinned):
        return None
    floor = max(int(v) for v in pinned)
    current = by_number[int(pinned[0])]["data"].get("imageId", "")
    newer = sorted((row for row in rows if row["number"] > floor), key=lambda row: row["number"], reverse=True)
    for image in dict.fromkeys(row["data"].get("imageId", "") for row in newer):
        if not image or image == current or image in rejected:
            continue
        chosen = []
        for version in pinned:
            shape = without_image(by_number[int(version)]["data"])
            match = next((row for row in newer if row["data"].get("imageId") == image
                          and without_image(row["data"]) == shape), None)
            if match is None:
                break
            chosen.append(str(match["number"]))
        if len(chosen) != len(pinned) or len(set(chosen)) != len(chosen):
            continue
        if acceptable(ec2, image, current):
            return Adoption(chosen, image)
    return None


def acceptable(ec2, image: str, current: str) -> bool:
    """This account's own overflow image (Owner=self), available, built by the builder, newer than the current."""
    try:
        rows = images(ec2, **{"Owner.1": "self", "ImageId.1": image})
    except AwsError as error:
        if error.code.startswith("InvalidAMIID"):
            return False
        raise
    if len(rows) != 1:
        return False
    row = rows[0]
    if row["state"] != "available" or row["tags"].get(TAG_KEY) != "1" or not row["tags"].get(TREE_TAG):
        return False
    old = image_or_none(ec2, current) if current else None
    return old is None or row["created"] > old["created"]


def launched_since(ledger: str, since: float) -> list[dict]:
    connection = sqlite3.connect(f"file:{ledger}?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(
            "SELECT instance_id, phase, prepared, launched, prepare_failures FROM vms WHERE launched >= ?", (since,))]
    finally:
        connection.close()


def verdict(vms: list[dict]) -> str:
    """confirmed: a VM on the new image prepared; failed: two ended after failed prepares and none prepared.

    A VM that ends unprepared without a failed prepare (a spot interruption, an idle close, a manual
    terminate) says nothing about the image and counts for neither.
    """
    if any(vm["prepared"] for vm in vms):
        return "confirmed"
    if sum(1 for vm in vms if vm["phase"] == "closed" and not vm["prepared"]
           and int(vm.get("prepare_failures") or 0) > 0) >= 2:
        return "failed"
    return "waiting"


def on_image(ec2, vms: list[dict], image: str) -> list[dict]:
    """Drop VMs EC2 still lists with another image; ones it no longer lists stay (launched after the switch)."""
    if not vms:
        return vms
    params = {"Filter.1.Name": "instance-id"}
    params.update({f"Filter.1.Value.{i}": vm["instance_id"] for i, vm in enumerate(vms, 1)})
    seen = {row["id"]: row["image"] for row in parse_instance_images(ec2.call("DescribeInstances", params))}
    return [vm for vm in vms if seen.get(vm["instance_id"], image) == image]


def write_versions(config_path: Path, chosen: list[str], now: float) -> None:
    """Point overflow.json at `chosen`, keeping every other key, owner and mode; keep a dated copy."""
    from cifleet.overflow import Config

    raw = json.loads(config_path.read_text())
    raw["launch_template_versions"] = list(chosen)
    stat = config_path.stat()
    stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    shutil.copy2(config_path, config_path.with_name(f"{config_path.name}.pre-adopt-{stamp}"))
    temp = config_path.with_name(f".{config_path.name}.adopt")
    temp.write_text(json.dumps(raw, indent=2) + "\n")
    os.chmod(temp, stat.st_mode & 0o777)
    try:
        os.chown(temp, stat.st_uid, stat.st_gid)
    except PermissionError:  # tests run unprivileged; on host3 the unit runs as root
        pass
    Config.load(str(temp))  # the scaler must accept it before it replaces the live file
    os.replace(temp, config_path)
    for old in sorted(config_path.parent.glob(f"{config_path.name}.pre-adopt-*"))[:-5]:
        old.unlink()


class Adopter:
    def __init__(self, *, config_path: str, state_path: str, ec2, restart, clock=time.time, log=print):
        self.config_path, self.state_path = Path(config_path), Path(state_path)
        self.ec2, self.restart, self.clock, self.log = ec2, restart, clock, log

    def state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"rejected": []}

    def save(self, state: dict) -> None:
        temp = self.state_path.with_name(self.state_path.name + ".tmp")
        temp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(temp, self.state_path)

    def run(self) -> str:
        from cifleet.overflow import Config

        config = Config.load(str(self.config_path))
        state = self.state()
        pending = state.get("pending")
        if pending and not pending.get("at"):
            # The switch did not finish (the restart failed or we died): finish it now.
            if list(config.launch_template_versions) != pending["versions"]:
                write_versions(self.config_path, pending["versions"], self.clock())
            self.restart()
            if pending.get("revert"):
                state.pop("pending")
                self.save(state)
                return f"finished reverting to {pending['versions']}"
            pending["at"] = self.clock()
            self.save(state)
            return f"finished switching to {pending['versions']}"
        if pending:
            vms = on_image(self.ec2, launched_since(config.ledger, pending["at"]), pending["image"])
            result = verdict(vms)
            if result == "waiting":
                newer = None
                if self.clock() - pending["at"] > 86400:  # an idle fleet: let a newer build replace it
                    newer = candidate(self.ec2, config.launch_template_id, list(config.launch_template_versions),
                                      set(state.get("rejected", [])))
                if newer is None:
                    return f"waiting for a VM on {pending['image']} to prepare"
                return self.switch(state, newer, pending["previous"], pending["previous_image"])
            if result == "failed":
                state["rejected"] = sorted(set(state.get("rejected", [])) | {pending["image"]})
                state["pending"] = {"image": pending["previous_image"], "versions": pending["previous"],
                                    "previous": pending["previous"], "previous_image": pending["previous_image"],
                                    "at": None, "revert": True}
                self.save(state)  # recorded before the config moves, so a crash resumes the revert
                write_versions(self.config_path, pending["previous"], self.clock())
                self.restart()
                state.pop("pending")
                self.save(state)
                return f"reverted to {pending['previous']}: VMs on {pending['image']} did not prepare"
            state["confirmed"] = {"image": pending["image"], "versions": pending["versions"], "at": self.clock()}
            state.pop("pending")
            self.save(state)
            self.log(f"confirmed {pending['image']}")
        pinned = list(config.launch_template_versions)
        if "$Default" in pinned:
            return "overflow.json uses $Default; adoption needs explicit versions"
        found = candidate(self.ec2, config.launch_template_id, pinned, set(state.get("rejected", [])))
        if found is None:
            return f"no newer image to adopt; staying on {pinned}"
        previous_image = next((row["data"].get("imageId", "") for row in versions(self.ec2, config.launch_template_id)
                               if str(row["number"]) == pinned[0]), "")
        return self.switch(state, found, pinned, previous_image)

    def switch(self, state: dict, found: Adoption, previous: list[str], previous_image: str) -> str:
        """Move to `found`, keeping `previous` (the last confirmed versions) as the fallback."""
        # Saved before the config moves: a crash between the two resumes the switch on the next run.
        state["pending"] = {"image": found.image, "versions": found.versions, "previous": previous,
                            "previous_image": previous_image, "at": None}
        self.save(state)
        write_versions(self.config_path, found.versions, self.clock())
        self.restart()
        state["pending"]["at"] = self.clock()  # evidence counts only from VMs the new config launched
        self.save(state)
        return f"adopted {found.image}: versions -> {found.versions}, fallback {previous}"


# -- entry point -------------------------------------------------------------------

def credentials() -> tuple[str, str]:
    env = dict(os.environ)
    creds = env.get("CREDENTIALS_DIRECTORY")
    if creds:
        for item in Path(creds).iterdir():
            env.setdefault(item.name, item.read_text().strip())
    key, secret = env.get("AWS_ACCESS_KEY_ID"), env.get("AWS_SECRET_ACCESS_KEY")
    if not key or not secret:
        raise SystemExit("AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY not set (the unit's credentials)")
    return key, secret


def locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def main(argv=None) -> int:
    from cifleet.overflow_aws import Ec2

    parser = argparse.ArgumentParser(prog="ci-fleet-overflow-image", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="build an image if the vm tree changed or the newest is old (host4)")
    build.add_argument("--config", default="/etc/ci-overflow-image/builder.json")
    build.add_argument("--force", action="store_true", help="build even if a fresh image holds this tree")
    tree = sub.add_parser("tree", help="print the vm tree hash the builder would tag")
    tree.add_argument("--source", default="/app")
    adopt = sub.add_parser("adopt", help="move overflow.json to newer verified versions, or revert (host3)")
    adopt.add_argument("--config", default="/etc/ci-overflow/overflow.json")
    adopt.add_argument("--state", default="/var/lib/ci-fleet-overflow-adopt/state.json")
    adopt.add_argument("--unit", default="ci-fleet-overflow.service")
    args = parser.parse_args(argv)
    if args.command == "tree":
        print(tree_hash(Path(args.source) / "deploy" / "overflow" / "vm"))
        return 0
    key, secret = credentials()
    if args.command == "build":
        config = BuilderConfig.load(args.config)
        lock = locked(Path(config.state_dir) / "build.lock")
        if lock is None:
            print("another build holds the lock", file=sys.stderr)
            return 1
        with lock:
            ec2 = Ec2(region=config.region, access_key=key, secret_key=secret,
                      launch_template_id=config.launch_template_id, timeout=60)
            result = Builder(config, ec2).run(force=args.force)
            Path(config.state_dir, "last.json").write_text(json.dumps({**result, "at": time.time()}, indent=2) + "\n")
            print(json.dumps(result))
        return 0
    from cifleet.overflow import Config

    config = Config.load(args.config)
    lock = locked(Path(args.state).with_suffix(".lock"))
    if lock is None:
        print("another adopt holds the lock", file=sys.stderr)
        return 1
    with lock:
        ec2 = Ec2(region=config.region, access_key=key, secret_key=secret, launch_template_id=config.launch_template_id)
        unit = args.unit
        adopter = Adopter(config_path=args.config, state_path=args.state, ec2=ec2,
                          restart=lambda: subprocess.run(["systemctl", "try-restart", unit], check=True))
        print(adopter.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
