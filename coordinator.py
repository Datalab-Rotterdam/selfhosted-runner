#!/usr/bin/env python3
"""Watch runners.yaml and reconcile runner containers via the docker CLI (host docker.sock).

Repos with `replicas: N` get N long-lived runners. Repos with `autoscale: {min, max}` get
ephemeral runners spawned on demand, based on queued jobs reported by the GitHub API.

Registration is verified with the same PAT the runners use (listing runners needs the same
permission as registering them). Permanent errors (bad PAT, no access) and repeated startup
failures block the repo instead of retrying forever.

Docker runners pull Docker Hub images through one shared pull-through mirror, `cache: true` entries keep
tool and package caches in a volume across jobs, and the disk check keeps both from filling Docker's disk.
"""
import fcntl
import hashlib
import io
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import yaml

CONFIG = Path(os.environ.get("RUNNERS_CONFIG", "/config/runners.yaml"))
DRAIN_REQUEST = CONFIG.with_name(".runner-drain")
RECONCILE_LOCK = Path("/tmp/selfhosted-runner-reconcile.lock")
INTERVAL = int(os.environ.get("POLL_INTERVAL", "5"))
SCALE_INTERVAL = int(os.environ.get("SCALE_INTERVAL", "15"))  # GitHub API polling
# an autoscaled runner is removed only after it stayed surplus and idle this long: every removal can race
# GitHub handing it a job, so a runner that may still get one is kept for a while
SCALE_DOWN_DELAY = int(os.environ.get("SCALE_DOWN_DELAY", "300"))
STOP_TIMEOUT = os.environ.get("STOP_TIMEOUT", "60")  # time for runner to deregister
REGISTER_TIMEOUT = int(os.environ.get("REGISTER_TIMEOUT", "120"))  # warn if not online by then
MAX_FAILURES = int(os.environ.get("MAX_FAILURES", "3"))  # startup failures before blocking
PULL_INTERVAL = int(os.environ.get("IMAGE_PULL_INTERVAL", "3600"))  # 0 = never pull, use local images
COORD_ID = os.environ.get("COORDINATOR_ID", "default")  # set a unique id per coordinator sharing one docker host
# a /28 per dind network: Docker's own pools hand out a /16 or /20 per network and run out after ~30
DIND_SUBNET_POOL = ipaddress.ip_network(os.environ.get("DIND_SUBNET_POOL", "172.16.0.0/16"))
DIND_SUBNET_PREFIX = 28
# below this much free space on Docker's disk the coordinator frees space; below half of it, no runners start
DISK_MIN_FREE = os.environ.get("DISK_MIN_FREE", "10%")
DISK_CHECK_INTERVAL = int(os.environ.get("DISK_CHECK_INTERVAL", "60"))
LABEL = "selfhosted-runner.managed"
COORD_LABEL = "selfhosted-runner.coordinator"
HASH_LABEL = "selfhosted-runner.hash"
POOL_LABEL = "selfhosted-runner.pool"
IMAGE_LABEL = "selfhosted-runner.images"  # image IDs the runner (and its daemon) were started from
SIDECAR_LABEL = "selfhosted-runner.sidecar"  # value: the runner the dind daemon belongs to
CACHE_LABEL = "selfhosted-runner.cache"  # value: the entry whose cache volume this is
MIRROR_LABEL = "selfhosted-runner.mirror"
DIND_IMAGE = "docker:29-dind"
MIRROR_IMAGE = "registry:3"
MIRROR = f"selfhosted-runner-mirror-{COORD_ID}"  # container and its volume
CACHE_DIR = "/cache"
# where tools look for their caches: the runner's tool cache (actions/setup-*), XDG_CACHE_HOME (Go build cache,
# Playwright browsers, golangci-lint, buf, pip), the pnpm store and Go modules
CACHE_ENV = {
    "RUNNER_TOOL_CACHE": f"{CACHE_DIR}/toolcache",
    "XDG_CACHE_HOME": f"{CACHE_DIR}/xdg",
    "npm_config_store_dir": f"{CACHE_DIR}/pnpm-store",
    "GOMODCACHE": f"{CACHE_DIR}/go-mod",
}
WORK_DIR = "/home/runner/actions-runner/_work"
TOKEN_FILE = ".registration-token"  # in /home/runner; entrypoint.sh deletes it after registering
RUNNER_UID = 1001
PROTOCOL_LABEL = "selfhosted-runner.protocol"
PROTOCOL = "2"  # runner image reads its registration token from TOKEN_FILE

HINTS = {
    401: "PAT rejected (invalid or expired)",
    403: "PAT lacks permission (repo: Administration read/write [+ Actions read for autoscale]; org: admin:org)",
    404: "not found: check the URL, and that the PAT has access to it",
}

started_at, registered, warned, next_try = {}, set(), set(), {}
idle_since, noted = {}, set()  # surplus idle runner -> since when; runners kept for a job, logged once


class Fatal(Exception):
    """Permanent API error: retrying won't help."""


class RateLimited(Exception):
    """GitHub asked us to slow down: API calls for this PAT are paused until the limit resets."""


def rate_limit_wait(e, msg):
    """Seconds to wait if `e` is a rate-limit response, else None.

    Secondary limits answer 403 (or 429) without `X-RateLimit-Remaining: 0`: without this check they
    look like a PAT without permission and would block the entry for good. Order as GitHub documents it:
    retry-after, then the primary limit's reset time, then at least a minute."""
    if e.code not in (403, 429):
        return None
    if e.headers.get("Retry-After", "").isdigit():
        return int(e.headers["Retry-After"])
    if e.headers.get("X-RateLimit-Remaining") == "0":
        reset = e.headers.get("X-RateLimit-Reset", "")
        return int(reset) - time.time() + 1 if reset.isdigit() else 60
    if e.code == 429 or "rate limit" in msg.lower():
        return 60
    return None


class Group:
    """One runners.yaml repo entry: shared PAT, API scope and health state."""

    paused = {}  # (api, pat) -> time API calls may resume: the rate limit is per PAT, not per entry

    def __init__(self, url, scope, pat, api):
        self.url, self.scope, self.pat, self.api = url, scope, pat, api
        self.online, self.busy, self.labels = set(), set(), {}
        self.last_refresh, self.checked, self.fails = 0.0, False, 0
        self.blocked = None
        self.next_spawn = 0.0
        self.etags = {}  # route -> (etag, response): a 304 doesn't count against the rate limit
        self.token = None  # (registration token, reuse until)

    @property
    def paused_until(self):
        return Group.paused.get((self.api, self.pat), 0.0)

    def pause(self, wait, msg):
        until = time.time() + max(wait, 5)
        if until > self.paused_until:
            if self.paused_until < time.time():
                log(f"{self.url}: GitHub rate limit, pausing API calls for {int(until - time.time())}s: {msg}")
            Group.paused[(self.api, self.pat)] = until

    def block(self, reason):
        if not self.blocked:
            self.blocked = reason
            log(f"{self.url}: BLOCKED, not retrying: {reason}. "
                "Fix it, then edit runners.yaml (URL/settings) or recreate the coordinator (new PAT).")

    def call(self, route, method="GET"):
        if time.time() < self.paused_until:
            raise RateLimited(f"API calls paused for {int(self.paused_until - time.time())}s")
        headers = {"Authorization": f"Bearer {self.pat}", "Accept": "application/vnd.github+json"}
        cached = self.etags.get(route) if method == "GET" else None
        if cached:
            headers["If-None-Match"] = cached[0]
        req = urllib.request.Request(f"{self.api}/{route}", method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read()
                data = json.loads(body) if body else None
                if method == "GET" and r.headers.get("ETag"):
                    if len(self.etags) > 2000:  # one per run polled: drop old runs now and then
                        self.etags.clear()
                    self.etags[route] = (r.headers["ETag"], data)
                return data
        except urllib.error.HTTPError as e:
            if e.code == 304 and cached:
                return cached[1]
            try:
                msg = json.load(e).get("message", "")
            except Exception:
                msg = ""
            wait = rate_limit_wait(e, msg)
            if wait is not None:
                self.pause(wait, msg)
                raise RateLimited(f"{e.code} {route.split('?')[0]}: {msg}")
            if e.code in HINTS:
                raise Fatal(f"{HINTS[e.code]} [{e.code} {route.split('?')[0]}: {msg}]")
            raise

    def pages(self, route, key, per_page=100):
        """Items of a paginated list, fetched page by page as the caller consumes them."""
        sep = "&" if "?" in route else "?"
        for page in range(1, 101):
            items = self.call(f"{route}{sep}per_page={per_page}&page={page}")[key]
            yield from items
            if len(items) < per_page:
                return

    def runners(self):
        return list(self.pages(f"{self.scope}/actions/runners", "runners"))

    def refresh(self):
        """Poll runner list (doubles as PAT/URL preflight). True if fresh data was fetched."""
        if (self.blocked or time.time() - self.last_refresh < SCALE_INTERVAL
                or time.time() < self.paused_until):
            return False
        self.last_refresh = time.time()
        try:
            runners = self.runners()
        except Fatal as e:
            self.block(str(e))
            return False
        except RateLimited:  # logged by pause()
            return False
        except Exception as e:
            log(f"{self.url}: GitHub API error (will retry): {e}")
            return False
        self.online = {r["name"] for r in runners if r["status"] == "online"}
        self.busy = {r["name"] for r in runners if r["busy"]}
        self.labels = {r["name"]: {l["name"].lower() for l in r.get("labels", [])} for r in runners}
        if not self.checked:
            log(f"{self.url}: PAT ok, {len(runners)} runner(s) registered")
        self.checked = True
        return True

    def registration_token(self):
        """Short-lived (1h) token that can only register runners: runners never see the PAT.

        Reused for 50 minutes, so a burst of spawns for a long queue costs one API call, not one per runner."""
        if not self.token or time.time() >= self.token[1]:
            token = self.call(f"{self.scope}/actions/runners/registration-token", method="POST")["token"]
            self.token = (token, time.time() + 50 * 60)
        return self.token[0]

    def deregister(self, name):
        """Remove a runner's registration (the container holds no PAT to do it itself)."""
        try:
            for r in self.runners():
                if r["name"] == name:
                    self.call(f"{self.scope}/actions/runners/{r['id']}", method="DELETE")
                    log(f"{name}: deregistered")
        except Exception as e:  # ephemeral runners deregister themselves; GitHub prunes the rest
            log(f"{name}: could not deregister: {e}")

    @property
    def ready(self):
        return self.checked and not self.blocked


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def docker(*args, env=None, check=True, data=None):
    return subprocess.run(
        ["docker", *args], check=check, capture_output=True, input=data, text=data is None,
        env={**os.environ, **(env or {})},
    )


def token_tar(token):
    """Tar stream for `docker cp -`: the token as a file only the runner user can read.

    Not an env var: a container's initial environment stays readable (/proc/1/environ, docker inspect)
    and jobs have sudo, so they could register rogue runners with it."""
    buf, data = io.BytesIO(), token.encode()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(TOKEN_FILE)
        info.size, info.mode, info.uid, info.gid = len(data), 0o400, RUNNER_UID, RUNNER_UID
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def spec_hash(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]


def parse(cfg):
    """-> (fixed: name -> (spec, group), pools: slug -> pool)"""
    defaults = cfg.get("defaults", {})
    image = cfg.get("image", "selfhosted-runner:local")
    mirror = bool(cfg.get("registry_mirror", True))
    prefix = cfg.get("name_prefix", "runner")
    fixed, pools, seen = {}, {}, set()
    for repo in cfg["repos"]:
        opts = {**defaults, **repo}
        url = opts["url"].rstrip("/")
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        slug = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")
        if slug in seen:
            raise ValueError(f"duplicate url: {url}")
        seen.add(slug)
        pat = os.environ.get(opts["pat_env"])
        if not pat:
            raise ValueError(f"env var {opts['pat_env']} not set (add to .env)")
        auto = opts.get("autoscale")
        is_org = "/" not in path
        api = opts.get("api_url", "https://api.github.com")
        group = Group(url, f"orgs/{path}" if is_org else f"repos/{path}", pat, api)
        env = {
            "REPO_URL": url,
            "RUNNER_LABELS": ",".join(opts.get("labels", [])),
            "RUNNER_EPHEMERAL": "true" if auto else str(bool(opts.get("ephemeral", False))).lower(),
        }
        if opts.get("group"):
            env["RUNNER_GROUP"] = opts["group"]
        if opts.get("api_url"):
            env["GITHUB_API_URL"] = opts["api_url"]
        if opts.get("cache"):
            env.update(CACHE_ENV)
        mode = opts.get("docker") or ("socket" if opts.get("docker_socket") else None)
        if mode not in (None, "socket", "dind"):
            raise ValueError(f"docker must be `dind` or `socket`: {url}")
        base = {"image": opts.get("image", image), "env": env, "docker": mode,
                "cache": f"{prefix}-{slug}" if opts.get("cache") else None,
                "mirror": mode == "dind" and mirror,
                "dind_image": opts.get("dind_image", DIND_IMAGE),
                "dind_runtime": opts.get("dind_runtime"),
                "dind_dns": opts.get("dind_dns"),
                "cpus": opts.get("cpus"), "memory": opts.get("memory"),
                "devices": list(opts.get("devices") or [])}

        if auto:
            if is_org and not opts.get("watch_repos"):
                raise ValueError(f"org autoscale needs `watch_repos` (no org-wide queue API): {url}")
            watch = [f"{path}/{r}" for r in opts["watch_repos"]] if is_org else [path]
            pools[slug] = {
                "base": base, "prefix": f"{prefix}-{slug}", "watch": watch, "group": group,
                "min": int(auto.get("min", 0)), "max": int(auto.get("max", 5)),
            }
            continue
        for i in range(1, int(opts.get("replicas", 1)) + 1):
            name = f"{prefix}-{slug}-{i}"
            fixed[name] = ({**base, "env": {**env, "RUNNER_NAME": name}}, group)
    return fixed, pools


def existing():
    """name -> {hash, pool, state, status}"""
    fmt = '{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Label "%s"}}\t{{.Label "%s"}}\t{{.Label "%s"}}' % (
        HASH_LABEL, POOL_LABEL, IMAGE_LABEL)
    res = docker("ps", "-a", "--filter", f"label={LABEL}=true",
                 "--filter", f"label={COORD_LABEL}={COORD_ID}", "--format", fmt)
    out = {}
    for line in res.stdout.splitlines():
        name, state, status, h, pool, images = line.split("\t")
        out[name] = {"hash": h, "pool": pool, "state": state, "status": status, "images": images}
    return out


class Images:
    """Pulls the configured images and pins each tag to an image ID.

    Containers start from the pinned ID, so a pull never changes a runner mid-flight, and a runner image
    is only adopted if it speaks this coordinator's PROTOCOL: a newer runner release than the coordinator
    keeps the last compatible image instead of breaking every runner."""

    def __init__(self):
        self.pinned, self.last_pull, self.warned = {}, {}, set()
        self.replaced = set()  # image IDs no longer pinned: removed once no container uses them

    def image_id(self, ref):
        res = docker("image", "inspect", "--format", "{{.Id}}\t{{with .Config.Labels}}{{index . \"%s\"}}{{end}}" % PROTOCOL_LABEL,
                     ref, check=False)
        if res.returncode:
            return None, None
        image_id, _, proto = res.stdout.rstrip("\n").partition("\t")
        return image_id, proto

    def refresh(self, ref, runner):
        """Pull `ref` when due; return the pinned image ID (or the ref itself if nothing is local yet)."""
        due = PULL_INTERVAL > 0 and time.time() - self.last_pull.get(ref, 0) >= PULL_INTERVAL
        if due or ref not in self.pinned:
            if due:
                self.last_pull[ref] = time.time()
                res = docker("pull", "-q", ref, check=False)
                if res.returncode and ref not in self.warned:  # local-only tag, registry down...
                    self.warned.add(ref)
                    log(f"cannot pull {ref}, using the local image: {res.stderr.strip().splitlines()[-1:]}")
            new, proto = self.image_id(ref)
            old = self.pinned.get(ref)
            if old and self.image_id(old)[0] is None:  # removed behind our back
                del self.pinned[ref]
                old = None
            if new and new != old:
                if runner and proto != PROTOCOL and old:
                    if (ref, new) not in self.warned:
                        self.warned.add((ref, new))
                        log(f"{ref}: new image needs runner protocol {proto or 'none'}, this coordinator speaks "
                            f"{PROTOCOL}; keeping {old[:19]}. Update the coordinator image.")
                else:
                    if old:
                        log(f"{ref}: updated to {new[:19]}, replacing idle runners")
                        self.replaced.add(old)
                    self.pinned[ref] = new
                    # own tag: an untagged image can be removed (pull moving the tag, image prune) while
                    # runners still need to be restarted from it
                    docker("tag", new, f"selfhosted-runner-pinned:{COORD_ID}-{hashlib.sha256(ref.encode()).hexdigest()[:12]}",
                           check=False)
        return self.pinned.get(ref, ref)

    def resolve(self, spec):
        """-> (runner image, dind image, label value naming both)"""
        runner = self.refresh(spec["image"], True)
        dind = self.refresh(spec["dind_image"], False) if spec["docker"] == "dind" else ""
        return runner, dind, f"{runner}+{dind}"

    def remove_replaced(self):
        """Remove images that updates replaced. Docker refuses while a container (even a stopped one) still
        uses one, or while it has another tag: those stay until the next try."""
        for image_id in list(self.replaced):
            if docker("rmi", image_id, check=False).returncode == 0 or self.image_id(image_id)[0] is None:
                self.replaced.discard(image_id)


images = Images()


def check_coordinator_image():
    """Log when a newer image for this coordinator itself is available (it cannot replace itself safely)."""
    me = docker("inspect", "--format", "{{.Config.Image}}\t{{.Image}}", os.environ.get("HOSTNAME", ""), check=False)
    if me.returncode:
        return
    ref, _, current = me.stdout.rstrip("\n").partition("\t")
    if docker("pull", "-q", ref, check=False).returncode == 0:
        new, _ = images.image_id(ref)
        if new and new != current and ("coordinator", new) not in images.warned:
            images.warned.add(("coordinator", new))
            log(f"newer coordinator image {ref} available: `docker compose pull && docker compose up -d`")


def sidecars():
    """runner name -> dind container name, for this coordinator"""
    res = docker("ps", "-a", "--filter", f"label={SIDECAR_LABEL}", "--filter", f"label={COORD_LABEL}={COORD_ID}",
                 "--format", '{{.Names}}\t{{.Label "%s"}}' % SIDECAR_LABEL)
    return {owner: name for name, owner in (l.split("\t") for l in res.stdout.splitlines())}


def drop_sidecar(name):
    """Remove a runner's dind daemon, network and volumes (fresh daemon per runner)."""
    docker("rm", "-f", "-v", f"{name}-dind", check=False)
    docker("network", "disconnect", "-f", f"{name}-net", MIRROR, check=False)  # else the network can't go
    docker("network", "rm", f"{name}-net", check=False)
    docker("volume", "rm", "-f", f"{name}-certs", f"{name}-work", check=False)


def limits(spec):
    """Resource limits and host devices, applied to the runner and its daemon alike."""
    args = [a for d in spec.get("devices", []) for a in ("--device", d)]
    if spec.get("cpus"):
        args += ["--cpus", str(spec["cpus"])]
    if spec.get("memory"):
        args += ["--memory", str(spec["memory"])]
    return args


_host_dns = None


def host_dns(image):
    """Upstream DNS servers as the host daemon hands them to containers on the default bridge.

    A daemon on a user network only sees Docker's embedded DNS (127.0.0.11), which its own containers
    cannot reach, so it would fall back to 8.8.8.8/8.8.4.4: blocked on many networks."""
    global _host_dns
    if _host_dns is None:
        res = docker("run", "--rm", "--network", "bridge", "--entrypoint", "cat", image, "/etc/resolv.conf",
                     check=False)
        _host_dns = [l.split()[1] for l in res.stdout.splitlines()
                     if l.startswith("nameserver") and not l.split()[1].startswith("127.")]
        log(f"dind upstream DNS: {', '.join(_host_dns) or 'none found, daemon default'}")
    return _host_dns


def create_network(name, labels):
    """Network for one runner and its daemon, on the first free /28 of DIND_SUBNET_POOL.

    Left to Docker, each network takes a /16 or /20 from its default pools, which hold ~30: the 31st dind
    runner on a host would fail to start."""
    ids = docker("network", "ls", "-q").stdout.split()
    res = docker("network", "inspect", "--format", "{{range .IPAM.Config}}{{.Subnet}} {{end}}", *ids, check=False)
    used = []
    for s in res.stdout.split():
        try:
            net = ipaddress.ip_network(s, strict=False)
        except ValueError:
            continue
        if net.version == DIND_SUBNET_POOL.version:
            used.append(net)
    for subnet in DIND_SUBNET_POOL.subnets(new_prefix=DIND_SUBNET_PREFIX):
        if any(subnet.overlaps(u) for u in used):
            continue
        res = docker("network", "create", *labels, "--subnet", str(subnet), name, check=False)
        if res.returncode == 0:
            return
        if "overlap" not in res.stderr:  # anything but losing a race for this subnet
            raise subprocess.CalledProcessError(res.returncode, res.args, res.stdout, res.stderr)
    raise subprocess.CalledProcessError(1, "network create", "",
                                        f"no free /{DIND_SUBNET_PREFIX} left in DIND_SUBNET_POOL {DIND_SUBNET_POOL}")


def start_sidecar(name, spec, dind_image, cache):
    """Private Docker daemon for one runner: own network, TLS client certs, shared workspace.

    Jobs get no access to the host daemon (other runners, the coordinator and its PATs). The daemon
    runs --privileged unless `dind_runtime` (e.g. sysbox-runc) can run it unprivileged. It pulls Docker
    Hub images through the shared mirror, and mounts the entry's cache volume where the runner has it, so
    `docker run -v /cache/...` in a job reaches the same files."""
    drop_sidecar(name)
    labels = ["--label", f"{SIDECAR_LABEL}={name}", "--label", f"{COORD_LABEL}={COORD_ID}"]
    create_network(f"{name}-net", labels)
    args = ["run", "-d", "--name", f"{name}-dind", *labels, "--network", f"{name}-net",
            "--network-alias", "docker", "-e", "DOCKER_TLS_CERTDIR=/certs",
            "-v", f"{name}-certs:/certs", "-v", f"{name}-work:{WORK_DIR}", *limits(spec)]
    if cache:
        args += ["-v", f"{cache}:{CACHE_DIR}"]
    if spec.get("dind_runtime"):
        args += ["--runtime", spec["dind_runtime"]]
    else:
        args += ["--privileged"]
    daemon = [a for d in spec.get("dind_dns") or host_dns(spec["dind_image"]) for a in ("--dns", d)]
    if spec.get("mirror"):
        connect_mirror(name)
        # a pull the mirror can't serve (mirror down, private image) goes to Docker Hub directly
        daemon += ["--registry-mirror", "http://mirror:5000"]
    docker(*args, dind_image, *daemon)


def connect_mirror(name):
    res = docker("network", "connect", "--alias", "mirror", f"{name}-net", MIRROR, check=False)
    if res.returncode and "already exists" not in res.stderr:
        log(f"{name}: cannot reach the registry mirror, pulling from Docker Hub: {res.stderr.strip()}")


mirror_retry = 0.0


def ensure_mirror():
    """Run the Docker Hub pull-through cache the dind daemons share, from the current registry image.

    In proxy mode the registry takes no pushes, so jobs cannot put images in it, and it drops what
    nobody pulled for a week. The disk check empties it when space runs low."""
    global mirror_retry
    image = images.refresh(MIRROR_IMAGE, False)
    res = docker("inspect", "--format", "{{.State.Running}}\t{{.Config.Image}}", MIRROR, check=False)
    if res.stdout.strip() == f"true\t{image}" or time.time() < mirror_retry:
        return
    if res.returncode == 0:
        log("restarting the registry mirror" if res.stdout.startswith("false") else "updating the registry mirror")
        docker("rm", "-f", MIRROR, check=False)
    else:
        log("starting the registry mirror (Docker Hub pull-through cache)")
    res = docker("run", "-d", "--name", MIRROR, "--label", f"{MIRROR_LABEL}=true", "--label", f"{COORD_LABEL}={COORD_ID}",
                 "--restart", "unless-stopped", "-e", "REGISTRY_PROXY_REMOTEURL=https://registry-1.docker.io",
                 # it joins every runner's network: it must not route between them
                 "--sysctl", "net.ipv4.ip_forward=0",
                 "-v", f"{MIRROR}:/var/lib/registry", image, check=False)
    if res.returncode:
        log(f"cannot start the registry mirror, dind runners pull from Docker Hub (retry in 5 minutes): {res.stderr.strip()}")
        mirror_retry = time.time() + 300
        return
    for owner in sidecars():  # a new container has none of the old one's networks
        connect_mirror(owner)


def cache_volumes():
    """-> {entry: [cache volume names, oldest first]} for this coordinator."""
    res = docker("volume", "ls", "--filter", f"label={COORD_LABEL}={COORD_ID}", "--filter", f"label={CACHE_LABEL}",
                 "--format", '{{.Name}}\t{{.Label "%s"}}' % CACHE_LABEL)
    out = {}
    def created(vol):  # <entry>-cache-<unix time>
        n = vol[0].rsplit("-", 1)[-1]
        return int(n) if n.isdigit() else 0
    for name, entry in sorted((l.split("\t") for l in res.stdout.splitlines()), key=created):
        out.setdefault(entry, []).append(name)
    return out


def cache_volume(entry):
    """The entry's current cache volume: the newest one. Older ones were dropped by the disk check and are
    removed once no runner uses them."""
    vols = cache_volumes().get(entry)
    return vols[-1] if vols else new_cache_volume(entry)


def new_cache_volume(entry, after=None):
    """Make a fresh, empty cache volume the entry's current one: runners started from now on use it."""
    last = after.rsplit("-", 1)[-1] if after else ""
    stamp = max(int(time.time()), int(last) + 1 if last.isdigit() else 0)
    name = f"{entry}-cache-{stamp}"
    docker("volume", "create", "--label", f"{CACHE_LABEL}={entry}", "--label", f"{COORD_LABEL}={COORD_ID}", name)
    return name


def remove_old_caches(entries):
    """Remove cache volumes that are no longer current, or whose entry no longer has `cache: true`.
    Docker refuses while a runner still uses one: it is tried again on the next check."""
    for entry, vols in cache_volumes().items():
        for name in vols if entry not in entries else vols[:-1]:
            if docker("volume", "rm", name, check=False).returncode == 0:
                log(f"removed cache volume {name}")


def parse_size(text):
    """Docker's sizes ("75.34MB", "1.2GB", "0B": decimal units) -> bytes."""
    m = re.fullmatch(r"([\d.]+)\s*([kKMGTP]?)B", text.strip())
    return float(m.group(1)) * 1000 ** " kMGTP".index(m.group(2).replace("K", "k") or " ") if m else 0


def parse_min_free(text):
    """DISK_MIN_FREE ("10%", "50g", "500m" or bytes) -> function of the disk size giving bytes."""
    v = text.strip().lower()
    if v.endswith("%"):
        pct = float(v[:-1])
        return lambda total: total * pct / 100
    units = {"k": 2 ** 10, "m": 2 ** 20, "g": 2 ** 30, "t": 2 ** 40}
    n = float(v[:-1]) * units[v[-1]] if v[-1:] in units else float(v)
    return lambda total: n


def gib(n):
    return f"{n / 2 ** 30:.1f} GiB"


class Disk:
    """Keeps Docker's disk from filling up with what the coordinator adds to it.

    Every DISK_CHECK_INTERVAL it removes images that updates replaced and cache volumes nobody uses any
    more. Below DISK_MIN_FREE it also removes old runner images, empties the registry mirror and drops
    the biggest cache volume (at most one per 10 minutes: a dropped cache frees its space only once the
    runners using it are gone). Below half of DISK_MIN_FREE no runner is started until space is freed."""

    def __init__(self):
        self.min_free = None  # from DISK_MIN_FREE on first use: main() reports a bad value
        self.last, self.low, self.critical, self.dropped = 0.0, False, False, 0.0
        self.root, self.helper = None, None

    def free(self):
        """-> (free bytes, disk size) of the filesystem holding Docker's data, or None if unknown."""
        if self.root is None:
            self.root = docker("info", "--format", "{{.DockerRootDir}}").stdout.strip()
            # in a container, the host path is only visible to a container that mounts it: use our own image
            me = docker("inspect", "--format", "{{.Image}}", os.environ.get("HOSTNAME", ""), check=False)
            self.helper = me.stdout.strip() if me.returncode == 0 else None
        if not self.helper:
            st = os.statvfs(self.root)
            return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
        res = docker("run", "--rm", "--network", "none", "--log-driver", "none", "-v", f"{self.root}:/docker-root:ro",
                     "--entrypoint", "df", self.helper, "-Pk", "/docker-root", check=False)
        fields = res.stdout.splitlines()[-1].split() if res.returncode == 0 and res.stdout.strip() else []
        if len(fields) < 4:
            log(f"cannot read free disk space of {self.root}: {res.stderr.strip()}")
            return None
        return int(fields[3]) * 1024, int(fields[1]) * 1024

    def check(self, entries, mirror):
        """entries: cache entries in use (they keep their current volume); mirror: whether it is in use."""
        if DISK_CHECK_INTERVAL <= 0 or time.time() - self.last < DISK_CHECK_INTERVAL:
            return
        self.last = time.time()
        try:
            self._check(entries, mirror)
        except Exception as e:  # never stop the runners being looked after
            log(f"disk check failed (will retry): {e}")

    def _check(self, entries, mirror):
        self.min_free = self.min_free or parse_min_free(DISK_MIN_FREE)
        images.remove_replaced()
        remove_old_caches(entries)
        if not mirror:
            docker("rm", "-f", MIRROR, check=False)
            docker("volume", "rm", MIRROR, check=False)
        measured = self.free()
        if not measured:
            return
        free, total = measured
        need = self.min_free(total)
        if free < need:
            if not self.low:
                log(f"Docker's disk ({self.root}) is low: {gib(free)} of {gib(total)} free, want {gib(need)}; freeing space")
            self.low = True
            free = self.reclaim(free, need, total, entries)
        elif self.low:
            log(f"Docker's disk has space again: {gib(free)} free")
            self.low = False
        critical = free < need / 2
        if critical != self.critical:
            log(f"Docker's disk has {gib(free)} free, under half of {gib(need)}: not starting runners until space is freed"
                if critical else "starting runners again")
        self.critical = critical

    def reclaim(self, free, need, total, entries):
        """Free space step by step, cheapest loss first, until there is enough. -> free bytes after."""
        def measure():
            m = self.free()
            return m[0] if m else free
        res = docker("image", "prune", "-f", "--filter", f"label={PROTOCOL_LABEL}", check=False)
        if res.returncode == 0 and (freed := res.stdout.strip().splitlines()[-1:]) and not freed[0].endswith(" 0B"):
            log(f"removed unused runner images: {freed[0]}")
            if (free := measure()) >= need:
                return free
        sizes = {}
        df = docker("system", "df", "-v", "--format", "{{json .Volumes}}", check=False)
        if df.returncode == 0:
            sizes = {v["Name"]: parse_size(v.get("Size", "0B")) for v in json.loads(df.stdout or "[]") or []}
        if sizes.get(MIRROR, 0) > 0:
            log(f"emptying the registry mirror ({gib(sizes[MIRROR])})")
            docker("rm", "-f", MIRROR, check=False)
            docker("volume", "rm", MIRROR, check=False)  # ensure_mirror starts a new, empty one
            if (free := measure()) >= need:
                return free
        current = {vols[-1]: entry for entry, vols in cache_volumes().items() if entry in entries}
        if current and time.time() - self.dropped >= 600:
            name = max(current, key=lambda v: sizes.get(v, 0))
            if sizes.get(name, 0) > 0:
                self.dropped = time.time()
                new_cache_volume(current[name], after=name)
                log(f"dropped cache volume {name} ({gib(sizes[name])}): new runners get an empty one, "
                    "it is removed once no runner uses it")
        return free


disk = Disk()


def forget(name):
    for s in (registered, warned, noted):
        s.discard(name)
    started_at.pop(name, None)
    idle_since.pop(name, None)


def remove(name, group=None):
    log(f"removing {name}")
    docker("stop", "-t", STOP_TIMEOUT, name, check=False)
    docker("rm", "-f", name, check=False)
    drop_sidecar(name)
    if group:
        group.deregister(name)
    forget(name)


def start(name, spec, group, pool=""):
    if DRAIN_REQUEST.is_file():  # a drain can arrive while reconcile is starting a batch
        return False
    if disk.critical:  # logged by the disk check
        return False
    log(f"starting {name}")
    forget(name)
    try:
        token = group.registration_token()
    except Fatal as e:
        group.block(f"cannot get a registration token: {e}")
        return False
    except Exception as e:
        log(f"{name}: cannot get a registration token (will retry): {e}")
        next_try[name] = group.next_spawn = time.time() + 30
        return False
    env = {**spec["env"], "RUNNER_NAME": name}
    runner_image, dind_image, image_label = images.resolve(spec)
    # no docker restart policy: the coordinator restarts runners so it can tell crashes from startup failures
    args = ["create", "--name", name,
            "--label", f"{LABEL}=true", "--label", f"{HASH_LABEL}={spec_hash(spec)}",
            "--label", f"{POOL_LABEL}={pool}", "--label", f"{COORD_LABEL}={COORD_ID}",
            "--label", f"{IMAGE_LABEL}={image_label}", *limits(spec)]
    if spec["docker"] == "dind":
        # in argv, not the subprocess env: there they would redirect the coordinator's own docker CLI
        args += ["-e", "DOCKER_HOST=tcp://docker:2376", "-e", "DOCKER_TLS_VERIFY=1",
                 "-e", "DOCKER_CERT_PATH=/certs/client"]
        args += ["--network", f"{name}-net", "-v", f"{name}-certs:/certs:ro", "-v", f"{name}-work:{WORK_DIR}"]
    elif spec["docker"] == "socket":
        args += ["-v", "/var/run/docker.sock:/var/run/docker.sock"]
    try:
        cache = cache_volume(spec["cache"]) if spec.get("cache") else None
    except subprocess.CalledProcessError as e:
        log(f"{name}: cannot create its cache volume (will retry): {e.stderr.strip()}")
        next_try[name] = group.next_spawn = time.time() + 30
        return False
    if cache:
        args += ["-v", f"{cache}:{CACHE_DIR}"]
    for k in env:
        args += ["-e", k]  # value passed via subprocess env, not argv
    try:
        if spec["docker"] == "dind":
            start_sidecar(name, spec, dind_image, cache)
        docker(*args, runner_image, env=env)
        proto = docker("inspect", "--format", '{{with .Config.Labels}}{{index . "%s"}}{{end}}' % PROTOCOL_LABEL, name).stdout.strip()
        if proto != PROTOCOL:
            docker("rm", "-f", name, check=False)
            drop_sidecar(name)
            group.block(f"runner image {spec['image']} is older than this coordinator (protocol {proto or 'none'}, "
                        f"need {PROTOCOL}): use the same release for both images, or `make build` for a local one")
            return False
        docker("cp", "-", f"{name}:/home/runner/", data=token_tar(token))
        if DRAIN_REQUEST.is_file():
            remove(name)
            return False
        docker("start", name)
        res = None
    except subprocess.CalledProcessError as e:
        res = e
    if res:
        docker("rm", "-f", name, check=False)
        drop_sidecar(name)
        err = res.stderr.decode() if isinstance(res.stderr, bytes) else res.stderr
        reason = err.strip().replace("\n", " | ")
        group.fails += 1
        log(f"failed to start {name} [{group.fails}/{MAX_FAILURES}]: {reason}")
        group.next_spawn = next_try[name] = time.time() + 10 * 2 ** group.fails
        if group.fails >= MAX_FAILURES:
            group.block(f"could not start {MAX_FAILURES} runners in a row, last error: {reason}")
        return False
    started_at[name] = time.time()
    return True


def exit_code(info):
    m = re.search(r"Exited \((\d+)\)", info["status"])
    return int(m.group(1)) if m else 1


def handle_exit(name, info, group):
    """Container stopped: remove it, and count it as a startup failure if it never registered."""
    code = exit_code(info)
    if name in registered or code == 0:
        log(f"{name}: exited (code {code})")
    else:
        tail = docker("logs", "--tail", "5", name, check=False)
        reason = (tail.stdout + tail.stderr).strip().replace("\n", " | ")
        group.fails += 1
        log(f"{name}: exited (code {code}) before registering "
            f"[{group.fails}/{MAX_FAILURES}]: {reason}")
        group.next_spawn = time.time() + 10 * 2 ** group.fails
        next_try[name] = group.next_spawn
        if group.fails >= MAX_FAILURES:
            group.block(f"{MAX_FAILURES} runner startups failed in a row, last error: {reason}")
    docker("rm", "-f", name, check=False)
    drop_sidecar(name)
    forget(name)


def check_registration(name, group):
    if name in group.online and name not in registered:
        registered.add(name)
        group.fails = 0
        log(f"{name}: registered and online")
    elif (name not in registered and name not in warned
          and time.time() - started_at.get(name, time.time()) > REGISTER_TIMEOUT):
        warned.add(name)
        log(f"{name}: not online after {REGISTER_TIMEOUT}s, check `docker logs {name}`")


def job_queue(pool, enough):
    """-> (queued self-hosted jobs counted up to `enough`, runners GitHub gave a job, whether every run was read).

    Each run costs an API call to list its jobs, so counting a long queue in full would spend the rate
    limit on jobs the pool has no room for anyway. A job names its runner as soon as GitHub assigns it,
    while the runner list marks that runner busy only some seconds later: `assigned` is what keeps
    scale-down off a runner that just got a job. Pass None for a drain, which checks every assignment."""
    group, n, assigned = pool["group"], 0, set()
    if enough is not None and enough <= 0:
        return 0, assigned, False
    for repo in pool["watch"]:
        for status in ("queued", "in_progress"):
            for run in group.pages(f"repos/{repo}/actions/runs?status={status}", "workflow_runs"):
                for job in group.pages(f"repos/{repo}/actions/runs/{run['id']}/jobs", "jobs"):
                    if job["status"] == "completed":
                        continue
                    if job.get("runner_name"):
                        assigned.add(job["runner_name"])
                    elif job["status"] == "queued" and "self-hosted" in job["labels"]:
                        n += 1
                        if enough is not None and n >= enough:
                            return n, assigned, False
    return n, assigned, True


def running_job(name):
    """Whether the runner's own log shows a job in progress: there is no API lag here.

    The runner logs `Running job: <job>` when it takes one and `Job <job> completed with result: ...` when
    it is done (an ephemeral runner then exits). A log that can't be read counts as busy."""
    res = docker("logs", "--tail", "200", name, check=False)
    if res.returncode:
        return True
    lines = res.stdout.splitlines()
    started = max((i for i, line in enumerate(lines) if "Running job:" in line), default=-1)
    done = max((i for i, line in enumerate(lines) if " completed with result:" in line), default=-1)
    return started > done


def retire(name, group, runner_id, why):
    """Deregister an idle runner, then remove its container. True if it was removed.

    Deregistered first, the runner takes no new job while it stops. A runner whose log shows a job is
    kept: it finishes the job, and an ephemeral one then exits and is cleaned up by handle_exit."""
    if running_job(name):
        log(f"{name}: kept, its log shows a job running")
        return False
    try:
        group.call(f"{group.scope}/actions/runners/{runner_id}", method="DELETE")
    except Exception as e:
        log(f"{name}: kept, could not deregister it: {e}")
        return False
    log(f"{name}: deregistered ({why})")
    remove(name)
    return True


def scale_down(slug, group, alive, count):
    """Remove `count` of the idle runners in `alive`.

    The busy lists are up to SCALE_INTERVAL old and the runner list lags behind job assignment, so check a
    fresh list and each runner's log right before deregistering it (retire). If GitHub refuses the delete,
    the runner is kept."""
    try:
        runners = {r["name"]: r for r in group.runners()}
    except Exception as e:
        log(f"{slug}: cannot check which runners are idle (will retry): {e}")
        return
    now = time.time()
    for name in alive:
        if count <= 0:
            return
        r = runners.get(name)
        if not r or r["busy"]:  # still registering, or running a job
            idle_since.pop(name, None)
            continue
        # ephemeral: a runner idle now and SCALE_DOWN_DELAY ago ran no job in between (it would have exited)
        if now - idle_since.setdefault(name, now) < SCALE_DOWN_DELAY:
            continue
        if retire(name, group, r["id"], "idle"):
            count -= 1


def spare_runners(group, alive, assigned):
    """Idle runners of the repo or org that are not this pool's (another coordinator's, on another Docker
    host, or registered by hand) and carry every label this pool's runners have: they take queued jobs
    as well. Without counting them, two coordinators for one org both start a runner for every queued
    job, and remove the surplus again, and each removal can race GitHub handing that runner a job."""
    own = [group.labels[n] for n in alive if n in group.labels]
    if not own:  # none of ours registered yet: nothing to compare labels with
        return 0
    need = set.intersection(*own)
    return sum(1 for n in (group.online - group.busy) - alive - assigned if need <= group.labels.get(n, set()))


def replace_when_idle(name, group, pool, why):
    """Remove a runner that has to be replaced (its settings changed) once it runs no job. True if removed.

    A runner never seen online has no job to lose once REGISTER_TIMEOUT has passed (after a coordinator
    restart, once the runner list has been read); one that is online goes through retire()."""
    if running_job(name):  # its own log: no API lag
        return False
    if name in group.online:
        if name in group.busy or name in (pool or {}).get("assigned", ()):
            return False
        rid = idle_id(name, group)
        return bool(rid) and retire(name, group, rid, why)
    if group.checked and time.time() - started_at.get(name, 0) > REGISTER_TIMEOUT:
        remove(name, group)
        return True
    return False


def scale_pool(slug, pool, alive):
    group = pool["group"]
    busy = group.busy & alive
    try:
        queued, assigned, complete = job_queue(pool, pool["max"] - len(busy))
    except Fatal as e:
        group.block(f"cannot read workflow runs: {e}")
        return
    except RateLimited:  # logged by pause()
        return
    except Exception as e:
        log(f"{slug}: GitHub API error (will retry): {e}")
        return
    pool["assigned"] = assigned  # for image updates in reconcile()
    busy |= assigned & alive
    for name in busy:
        idle_since.pop(name, None)
    spare = spare_runners(group, alive, assigned)
    target = max(pool["min"], min(pool["max"], len(busy) + max(0, queued - spare)))
    if len(alive) < target and time.time() >= group.next_spawn:
        log(f"{slug}: queued={queued} busy={len(busy)} alive={len(alive)} other idle={spare} -> +{target - len(alive)}")
        for _ in range(target - len(alive)):
            if not start(f"{pool['prefix']}-{uuid.uuid4().hex[:6]}", pool["base"], group, pool=slug):
                break
    elif len(alive) > target and complete:
        # a cut-short scan only happens while the queue fills `max`: surplus runners then take jobs and exit
        scale_down(slug, group, sorted(alive - busy), len(alive) - target)


def idle_id(name, group):
    """The runner's id if a fresh list (not the cached one) shows it registered and idle, else None."""
    try:
        runners = group.runners()
    except Exception:
        return None
    return next((r["id"] for r in runners if r["name"] == name and not r["busy"]), None)


def reconcile(fixed, pools):
    groups = {id(g): g for _, g in fixed.values()} | {id(p["group"]): p["group"] for p in pools.values()}
    specs = [s for s, _ in fixed.values()] + [p["base"] for p in pools.values()]
    mirror = any(s.get("mirror") for s in specs)
    if mirror:
        ensure_mirror()
    if specs:  # no entries: no config loaded yet, so no telling which caches are still wanted
        disk.check({s["cache"] for s in specs if s.get("cache")}, mirror)
    refreshed = {id(g): g.refresh() for g in groups.values()}
    current = {}  # spec hash -> image label runners should carry

    alive = {slug: set() for slug in pools}
    have = existing()
    for owner in sidecars().keys() - have.keys():  # runner gone (e.g. coordinator restarted mid-removal)
        drop_sidecar(owner)
    for name, info in have.items():
        pool = pools.get(info["pool"]) if info["pool"] else None
        if pool:
            spec, group = pool["base"], pool["group"]
        elif name in fixed:
            (spec, group) = fixed[name]
        else:
            # no longer in config, so no PAT to ask GitHub with: its log decides, and a job it runs ends first
            if info["state"] == "running" and running_job(name):
                if name not in noted:
                    noted.add(name)
                    log(f"{name}: no longer in config, removed once its job is done")
                continue
            remove(name)
            continue
        if info["hash"] != spec_hash(spec) and info["state"] == "running":
            if not replace_when_idle(name, group, pool, "settings changed"):
                if name not in noted:
                    noted.add(name)
                    log(f"{name}: settings changed, replaced once it runs no job")
                check_registration(name, group)
                if pool:
                    alive[info["pool"]].add(name)
        elif info["hash"] != spec_hash(spec):
            remove(name, group)
        elif info["state"] != "running":
            handle_exit(name, info, group)
        elif (info["images"] != current.setdefault(info["hash"], images.resolve(spec)[2])
              and name in registered and name not in group.busy
              and name not in (pool or {}).get("assigned", ())
              and (rid := idle_id(name, group)) and retire(name, group, rid, "image updated")):
            continue  # restarted below from the new image
        else:
            check_registration(name, group)
            if pool:
                alive[info["pool"]].add(name)

    have = existing()
    for name, (spec, group) in fixed.items():
        if name not in have and group.ready and time.time() >= next_try.get(name, 0):
            start(name, spec, group)
    for slug, pool in pools.items():
        if pool["group"].ready and refreshed[id(pool["group"])]:
            scale_pool(slug, pool, alive[slug])


def runner_group(name, info, fixed, pools):
    pool = pools.get(info["pool"])
    return pool["group"] if pool else fixed.get(name, (None, None))[1]


def drain_group(group, pool, names, idle):
    try:
        runners = {r["name"]: r for r in group.runners()}
    except Exception as e:
        for name in names:
            idle.pop(name, None)
        log(f"{group.url}: cannot check runners for drain (will retry): {e}")
        return

    now = time.time()
    candidates = []
    for name in names:
        runner = runners.get(name)
        if runner is None and now - started_at.setdefault(name, now) < REGISTER_TIMEOUT:
            continue  # give a container that is still registering time to appear on GitHub
        if runner and runner["busy"]:
            idle.pop(name, None)
        elif now - idle.setdefault(name, now) >= SCALE_INTERVAL:
            candidates.append(name)  # GitHub's busy flag can lag a new assignment
    if not candidates:
        return

    assigned = set()
    if pool:
        try:
            _, assigned, _ = job_queue(pool, None)
        except Exception as e:
            log(f"{group.url}: cannot check job assignments for drain (will retry): {e}")
            return

    for name in candidates:
        if not DRAIN_REQUEST.is_file():
            return
        if name in assigned:
            idle.pop(name, None)
        elif name in runners:
            retire(name, group, runners[name]["id"], "draining")
        elif not running_job(name):
            remove(name)


def drain(fixed, pools, idle):
    """Retire the existing runners while normal reconciliation and scaling are paused."""
    have = existing()
    for owner in sidecars().keys() - have.keys():
        drop_sidecar(owner)
    for name in idle.keys() - have.keys():
        idle.pop(name)

    candidates = {}
    for name, info in have.items():
        if not DRAIN_REQUEST.is_file():
            return
        group = runner_group(name, info, fixed, pools)
        if info["state"] in ("created", "exited", "dead"):
            remove(name, group)
        elif group is None:
            if name not in noted:
                noted.add(name)
                log(f"{name}: cannot drain without its runners.yaml entry")
        elif info["state"] == "running" and not running_job(name):
            _, names = candidates.setdefault(group, (pools.get(info["pool"]), []))
            names.append(name)
        else:
            idle.pop(name, None)

    for group, (pool, names) in candidates.items():
        drain_group(group, pool, names, idle)


def wait_for_drain():
    """Wait for the requested drain from a second process inside the coordinator container."""
    previous = None
    while True:
        with RECONCILE_LOCK.open("a") as lock:
            # An in-flight reconcile may still create a runner. Check only after that pass has finished.
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not DRAIN_REQUEST.is_file():
                sys.exit(f"Drain is inactive. Create {DRAIN_REQUEST.name} next to {CONFIG.name} to request it.")
            remaining = len(existing()), len(sidecars())
            if remaining == (0, 0) and DRAIN_REQUEST.is_file():
                log("Drain complete. This coordinator has no runner containers or sidecars left.")
                return
        if remaining != previous:
            log(f"Draining: {remaining[0]} runner container(s) and {remaining[1]} sidecar(s) remaining")
            previous = remaining
        time.sleep(INTERVAL)


def down():
    try:
        fixed, pools = parse(yaml.safe_load(CONFIG.read_bytes()))
    except Exception as e:
        log(f"cannot read {CONFIG}, removing runners without deregistering: {e}")
        fixed, pools = {}, {}
    for name, info in existing().items():
        remove(name, runner_group(name, info, fixed, pools))
    nets = docker("network", "ls", "--filter", f"label={SIDECAR_LABEL}", "--filter",
                  f"label={COORD_LABEL}={COORD_ID}", "--format", '{{.Label "%s"}}' % SIDECAR_LABEL)
    for owner in set(sidecars()) | set(nets.stdout.split()):
        drop_sidecar(owner)
    docker("rm", "-f", MIRROR, check=False)  # its volume and the cache volumes stay for the next start


def main():
    if DIND_SUBNET_POOL.prefixlen > DIND_SUBNET_PREFIX:
        sys.exit(f"DIND_SUBNET_POOL {DIND_SUBNET_POOL} is smaller than one /{DIND_SUBNET_PREFIX} network")
    try:
        parse_min_free(DISK_MIN_FREE)
    except (ValueError, IndexError):
        sys.exit(f"DISK_MIN_FREE must be a percentage (10%), a size (50g, 500m) or bytes: {DISK_MIN_FREE!r}")
    if "--down" in sys.argv:
        down()
        return
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # leave runners running
    fixed, pools, last, loaded = {}, {}, None, False
    drain_idle = {}
    coord_checked = 0.0
    while True:
        raw = None
        ready = False
        try:
            if (not DRAIN_REQUEST.is_file() and PULL_INTERVAL > 0
                    and time.time() - coord_checked >= PULL_INTERVAL):
                coord_checked = time.time()
                check_coordinator_image()
            raw = CONFIG.read_bytes()
            if raw != last:
                log(f"loading {CONFIG}")
                fixed, pools = parse(yaml.safe_load(raw))
                last, loaded = raw, True
        except Exception as e:  # keep last good config on bad edits
            log(f"error: {e}")
            last = None if raw is None else raw
        else:
            ready = loaded  # a config that never loaded must not read as "no runners wanted"
        try:
            with RECONCILE_LOCK.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if DRAIN_REQUEST.is_file():
                    drain(fixed, pools, drain_idle)
                else:
                    drain_idle.clear()
                    if ready:
                        reconcile(fixed, pools)
        except Exception as e:
            log(f"error: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
