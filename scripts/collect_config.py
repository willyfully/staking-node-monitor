#!/usr/bin/env python3
"""Publish the staking stack's configuration through node_exporter's textfile collector, so the
monitor can journal every change (client switched, pruning mode, MEV relays, image upgraded...).

Reads, on the machine where it runs:
  - Rocket Pool Smartnode settings:  ~/.rocketpool*/user-settings.yml
  - NodeSet Hyperdrive settings:     ~/.hyperdrive*/user-settings.yml
  - any extra YAML file given with --file NAME=PATH
  - running Docker containers and their images (if docker is available)

Secrets (passwords, API keys, tokens, webhooks, keys, mnemonics, credentials in URLs) are never
written: they are replaced by <set> or <empty>.

Run from root's crontab every 15 minutes, e.g. /etc/cron.d/staking-config:
  */15 * * * * root /usr/bin/python3 /opt/staking-node-monitor/scripts/collect_config.py

Options:
  --home DIR      home folder(s) to search (default: every folder in /home, and /root)
  --file NAME=PATH extra YAML file to publish under source NAME (repeatable)
  --out PATH      output file (default /var/lib/prometheus/node-exporter/staking_config.prom)
  --print         print the metrics instead of writing them
"""

import argparse
import glob
import os
import re
import subprocess
import sys
import tempfile
import time

SECRET_KEY_RE = re.compile(r"pass|secret|token|api_?key|priv|mnemonic|webhook|jwt|credential|auth|seed|"
                           r"(^|[._])key$", re.I)
URL_CREDENTIALS_RE = re.compile(r"(\w+://)[^/@\s]+@")
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}")  # image digests: noise next to the tag
DEFAULT_OUT = "/var/lib/prometheus/node-exporter/staking_config.prom"


def parse_yaml(text):
    """Minimal YAML reader for settings files: nested mappings, scalars and simple lists.
    Returns a flat {dotted.key: value} dict. Block scalars and anchors are skipped."""
    flat, stack = {}, []  # stack of (indent, key)
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        while stack and stack[-1][0] >= indent and not body.startswith("- "):
            stack.pop()
        if body.startswith("- "):  # list item: append to the parent key
            parent = ".".join(k for _, k in stack)
            item = _scalar(body[2:])
            flat[parent] = f"{flat[parent]}, {item}" if flat.get(parent) else item
            continue
        if ":" not in body:
            continue
        key, _, value = body.partition(":")
        key = key.strip().strip("'\"")
        value = value.strip()
        path = ".".join([k for _, k in stack] + [key])
        if value in ("", "|", ">", "|-", ">-"):
            stack.append((indent, key))
            if value == "":
                flat.setdefault(path, "")
        else:
            flat[path] = _scalar(value)
    return {k: v for k, v in flat.items() if v != "" or not any(o.startswith(k + ".") for o in flat)}


def _scalar(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def redact(key, value):
    if SECRET_KEY_RE.search(key.split(".")[-1]):
        return "<set>" if value else "<empty>"
    return DIGEST_RE.sub("", URL_CREDENTIALS_RE.sub(r"\1<credentials>@", value))


def _esc(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def collect(homes, files):
    sources = []
    for home in homes:
        for pattern in (".rocketpool*/user-settings.yml", ".hyperdrive*/user-settings.yml"):
            for path in sorted(glob.glob(os.path.join(home, pattern))):
                name = os.path.basename(os.path.dirname(path)).lstrip(".")
                if len(homes) > 1:
                    name = f"{os.path.basename(home)}/{name}"
                sources.append((name, path))
    sources += files
    lines = ["# HELP staking_config_info Staking stack settings (secrets redacted).",
             "# TYPE staking_config_info gauge"]
    for name, path in sources:
        try:
            with open(path, encoding="utf-8") as f:
                settings = parse_yaml(f.read())
        except OSError as e:
            print(f"warning: cannot read {path}: {e}", file=sys.stderr)
            continue
        for key, value in sorted(settings.items()):
            lines.append(f'staking_config_info{{source="{_esc(name)}",key="{_esc(key)}",'
                         f'value="{_esc(redact(key, value))}"}} 1')
    lines += ["# HELP staking_container_info Running Docker containers and their images.",
              "# TYPE staking_container_info gauge"]
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"],
                             capture_output=True, text=True, timeout=30)
        for row in sorted(out.stdout.splitlines()):
            if "\t" in row:
                name, image = row.split("\t", 1)
                lines.append(f'staking_container_info{{name="{_esc(name)}",image="{_esc(image)}"}} 1')
    except (OSError, subprocess.SubprocessError):
        pass
    lines.append(f"staking_config_collected_timestamp_seconds {int(time.time())}")
    return "\n".join(lines) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--home", action="append")
    p.add_argument("--file", action="append", default=[], metavar="NAME=PATH")
    p.add_argument("--out", default=DEFAULT_OUT)
    p.add_argument("--print", action="store_true")
    args = p.parse_args()
    homes = args.home or sorted(glob.glob("/home/*")) + ["/root"]
    files = [tuple(f.split("=", 1)) for f in args.file]
    text = collect([h for h in homes if os.path.isdir(h)], files)
    if args.print:
        sys.stdout.write(text)
        return 0
    folder = os.path.dirname(args.out)
    if not os.path.isdir(folder):
        print(f"error: {folder} does not exist. Install node_exporter's Debian/Ubuntu package "
              "(prometheus-node-exporter), which creates and reads this folder, or give the folder your "
              "node_exporter reads with --out.", file=sys.stderr)
        return 1
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".staking_config.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, args.out)  # atomic: node_exporter never reads a half-written file
    return 0


if __name__ == "__main__":
    sys.exit(main())
