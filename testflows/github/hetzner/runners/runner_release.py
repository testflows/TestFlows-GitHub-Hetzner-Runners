# Copyright 2023 Katteli Inc.
# TestFlows.com Open-Source Software Testing Framework (http://testflows.com)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import re
import time
import threading

from .actions import Action
from .request import request
from .config import actions_runner as ActionsRunner

latest_release_url = "https://api.github.com/repos/actions/runner/releases/latest"

# how long to use the looked up release before checking again
refresh_interval = 3600
# how long to wait before checking again after a failed lookup
retry_interval = 300

_lock = threading.Lock()
_latest: ActionsRunner = None
_next_check: float = None


def fetch_latest_release():
    """Fetch the latest GitHub Actions runner release and its checksums.

    The release is public, so no token is sent.
    """
    release, _ = request(
        latest_release_url,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        format="json",
        timeout=10,
        max_retries=0,
    )

    version = release["tag_name"]
    if version.startswith("v"):
        version = version[1:]
    # values end up in a shell command, so never use anything unexpected
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"unexpected runner version '{version}'")

    digests = {asset["name"]: asset.get("digest") for asset in release["assets"]}
    sha256 = {}

    for arch in ("x64", "arm64"):
        name = f"actions-runner-linux-{arch}-{version}.tar.gz"
        match = re.fullmatch(r"sha256:([0-9a-f]{64})", digests.get(name) or "")
        if not match:
            raise ValueError(f"no SHA-256 checksum published for {name}")
        sha256[arch] = match.group(1)

    return ActionsRunner(version=version, sha256=sha256)


def get_latest_release(server_name: str = ""):
    """Get the latest GitHub Actions runner release.

    If the lookup fails, return the last release found
    or None if there isn't one.
    """
    global _latest, _next_check

    with _lock:
        if _next_check is None or time.monotonic() >= _next_check:
            _next_check = time.monotonic() + retry_interval

            with Action(
                "Looking up the latest GitHub Actions runner release",
                ignore_fail=True,
                server_name=server_name,
            ) as action:
                _latest = fetch_latest_release()
                _next_check = time.monotonic() + refresh_interval
                action.note(f"found {_latest.version}")

        return _latest
