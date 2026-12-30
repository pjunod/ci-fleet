"""Build a sanitized, read-only S3 inventory response for the owner socket."""

from __future__ import annotations

import configparser
import json
import os
from pathlib import Path

from .artifact_storage import S3Inventory, inventory_error

CREDENTIAL_NAME = "artifact-aws-profile"


def shared_credentials(path):
    with Path(path).open("rb") as source:
        raw = source.read(16385)
    if len(raw) > 16384:
        raise ValueError("oversized AWS profile")
    profile = configparser.ConfigParser(interpolation=None)
    profile.read_string(raw.decode("utf-8"))
    section = profile["default"]
    return section["aws_access_key_id"], section["aws_secret_access_key"], section.get("aws_session_token")


def probe(inventory):
    try:
        return {"schema_version": 1, **inventory()}
    except Exception as error:
        return {"schema_version": 1, **inventory_error(error)}


def main():
    # systemd supplies the protected provider profile. The accepted socket becomes
    # stdout. Its peer does not supply a bucket, prefix, command, or arguments.
    inventory = S3Inventory(lambda: shared_credentials(Path(os.environ["CREDENTIALS_DIRECTORY"]) / CREDENTIAL_NAME))
    print(json.dumps(probe(inventory), separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
