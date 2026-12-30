"""The few EC2 calls the overflow scaler makes, signed with SigV4 (standard library only).

docs/OPERATIONS.md explains the design. The scaler's IAM user may only launch
the one launch template, tag at launch, and stop or terminate instances tagged
`plurx-overflow=1` (deploy/overflow/iam-policy.json). So this client carries no
general EC2 surface: launch, describe the tagged fleet, read spot request
status, terminate. Every reply is XML; only the fields the scaler reads are
parsed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

EC2_VERSION = "2016-11-15"
TAG_KEY = "plurx-overflow"
# `terminated` is listed on purpose: EC2 keeps a terminated instance visible for about an hour, so the
# scaler sees how each VM ended. Without it, a VM that passes shutting-down between two ticks (a spot
# interruption, or the scaler's own terminate) simply disappears and reads as `vanished`.
FLEET_STATES = ("pending", "running", "stopping", "stopped", "shutting-down", "terminated")
CAPACITY_ERRORS = ("InsufficientInstanceCapacity", "SpotMaxPriceTooLow", "MaxSpotInstanceCountExceeded",
                   "InstanceLimitExceeded", "VcpuLimitExceeded", "Unsupported",
                   "InsufficientFreeAddressesInSubnet")  # per zone: another zone may still have room


class AwsError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"AWS {status} {code}: {message}")
        self.status, self.code, self.message = status, code, message

    @property
    def capacity(self) -> bool:
        """True when another instance type or market might succeed."""
        return self.code in CAPACITY_ERRORS


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sigv4_headers(*, method: str, host: str, path: str, query: str, payload: bytes, region: str,
                  service: str, access_key: str, secret_key: str, now: dt.datetime,
                  extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return the headers that authenticate one request (AWS Signature Version 4).

    `query` must already be canonical (sorted, RFC 3986 encoded). Headers signed:
    host, x-amz-date, plus `extra` (lower-cased names). Tested against AWS's
    published `get-vanilla` vector.
    """
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    headers = {"host": host, "x-amz-date": amz_date}
    headers.update({k.lower(): v for k, v in (extra or {}).items()})
    names = sorted(headers)
    canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in names)
    signed = ";".join(names)
    canonical = "\n".join([method, path, query, canonical_headers, signed, hashlib.sha256(payload).hexdigest()])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _sign(_sign(_sign(_sign(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out = {name: headers[name] for name in names if name != "host"}
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={signed}, Signature={signature}")
    return out


def _strip(root: ET.Element) -> ET.Element:
    for element in root.iter():
        if "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]
    return root


def _text(element: ET.Element | None, path: str, default: str = "") -> str:
    found = element.find(path) if element is not None else None
    return (found.text or default) if found is not None else default


def parse_instances(xml: bytes) -> list[dict]:
    """DescribeInstances / RunInstances → [{id, state, type, zone, private_ip, launch_time, lifecycle, name}]."""
    root = _strip(ET.fromstring(xml))
    rows = []
    for item in root.iter("item"):
        if item.find("instanceId") is None or item.find("instanceState") is None:
            continue
        tags = {_text(tag, "key"): _text(tag, "value") for tag in item.findall("tagSet/item")}
        rows.append({
            "id": _text(item, "instanceId"),
            "state": _text(item, "instanceState/name"),
            "type": _text(item, "instanceType"),
            "zone": _text(item, "placement/availabilityZone") or None,
            "private_ip": _text(item, "privateIpAddress") or None,
            "launch_time": _text(item, "launchTime"),
            "lifecycle": _text(item, "instanceLifecycle") or "on-demand",
            "spot_request": _text(item, "spotInstanceRequestId") or None,
            "name": tags.get("Name", ""),
            "tagged": tags.get(TAG_KEY) == "1",
        })
    return rows


def parse_spot_status(xml: bytes) -> dict[str, str]:
    """DescribeSpotInstanceRequests → {instance_id: status code} (e.g. marked-for-termination)."""
    root = _strip(ET.fromstring(xml))
    out = {}
    for item in root.iter("item"):
        instance = _text(item, "instanceId")
        if instance and item.find("status") is not None:
            out[instance] = _text(item, "status/code")
    return out


def parse_error(xml: bytes) -> tuple[str, str]:
    try:
        root = _strip(ET.fromstring(xml))
    except ET.ParseError:
        return "Unparsed", xml[:200].decode("utf-8", "replace")
    error = root.find(".//Error")
    return _text(error, "Code", "Unknown"), _text(error, "Message")


class Ec2:
    """One region, one launch template, one tag. `opener` and `clock` are injectable for tests."""

    def __init__(self, *, region: str, access_key: str, secret_key: str, launch_template_id: str,
                 opener=None, clock=None, timeout: float = 20.0):
        self.region = region
        self.host = f"ec2.{region}.amazonaws.com"
        self.access_key, self.secret_key = access_key, secret_key
        self.launch_template_id = launch_template_id
        self.opener = opener or urllib.request.urlopen
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.timeout = timeout

    def call(self, action: str, params: dict[str, str]) -> bytes:
        body = urllib.parse.urlencode(sorted({"Action": action, "Version": EC2_VERSION, **params}.items()),
                                      quote_via=urllib.parse.quote).encode()
        content_type = "application/x-www-form-urlencoded; charset=utf-8"
        headers = sigv4_headers(method="POST", host=self.host, path="/", query="", payload=body,
                                region=self.region, service="ec2", access_key=self.access_key,
                                secret_key=self.secret_key, now=self.clock(),
                                extra={"content-type": content_type})
        request = urllib.request.Request(f"https://{self.host}/", data=body, method="POST")
        for name, value in headers.items():
            request.add_header(name, value)
        try:
            with self.opener(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            try:
                code, message = parse_error(error.read(4000))
            finally:
                error.close()
            raise AwsError(error.code, code, message) from None
        except (urllib.error.URLError, OSError) as error:
            raise AwsError(0, "NoAnswer", repr(error)) from None

    def launch(self, *, name: str, instance_type: str, spot: bool, version: str = "$Default") -> dict:
        """Launch one instance from the template; the template carries AMI, disk, network, IMDS-off.

        `version` picks the zone: each template version names one subnet (docs/OPERATIONS.md, "Zones").
        """
        params = {
            "LaunchTemplate.LaunchTemplateId": self.launch_template_id,
            "LaunchTemplate.Version": version,
            "MinCount": "1", "MaxCount": "1",
            "InstanceType": instance_type,
            "TagSpecification.1.ResourceType": "instance",
            "TagSpecification.1.Tag.1.Key": TAG_KEY, "TagSpecification.1.Tag.1.Value": "1",
            "TagSpecification.1.Tag.2.Key": "Name", "TagSpecification.1.Tag.2.Value": name,
            "TagSpecification.2.ResourceType": "volume",
            "TagSpecification.2.Tag.1.Key": TAG_KEY, "TagSpecification.2.Tag.1.Value": "1",
        }
        if spot:
            params.update({"InstanceMarketOptions.MarketType": "spot",
                           "InstanceMarketOptions.SpotOptions.SpotInstanceType": "one-time",
                           "InstanceMarketOptions.SpotOptions.InstanceInterruptionBehavior": "terminate"})
        rows = parse_instances(self.call("RunInstances", params))
        if len(rows) != 1:
            raise AwsError(200, "UnexpectedReply", f"RunInstances returned {len(rows)} instances")
        return rows[0]

    def fleet(self) -> list[dict]:
        """Every instance this scaler launched, terminated ones included while EC2 still lists them:
        tagged and from its launch template.

        The tag alone is not enough: the edge VM and other overflow infrastructure carry it too, and
        reconcile would treat them as orphans to adopt and terminate. EC2 itself tags every instance
        launched from a template with `aws:ec2launchtemplate:id`; the IAM policy and the guard Lambda
        key termination on the same tag (docs/OPERATIONS.md, "Key decisions").
        """
        params = {"Filter.1.Name": f"tag:{TAG_KEY}", "Filter.1.Value.1": "1",
                  "Filter.2.Name": "tag:aws:ec2launchtemplate:id", "Filter.2.Value.1": self.launch_template_id,
                  "Filter.3.Name": "instance-state-name"}
        for index, state in enumerate(FLEET_STATES, 1):
            params[f"Filter.3.Value.{index}"] = state
        return parse_instances(self.call("DescribeInstances", params))

    def spot_status(self, instance_ids: list[str]) -> dict[str, str]:
        """Spot request status by instance, filtered by instance id (a request id that has aged out
        would fail the whole call with InvalidSpotInstanceRequestID.NotFound; a filter never does)."""
        if not instance_ids:
            return {}
        params = {"Filter.1.Name": "instance-id"}
        params.update({f"Filter.1.Value.{i}": iid for i, iid in enumerate(instance_ids, 1)})
        return parse_spot_status(self.call("DescribeSpotInstanceRequests", params))

    def terminate(self, instance_ids: list[str]) -> None:
        if instance_ids:
            self.call("TerminateInstances", {f"InstanceId.{i}": iid for i, iid in enumerate(instance_ids, 1)})
