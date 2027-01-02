#!/usr/bin/env python3
"""Refresh the pins and locks a Dependabot cargo pull request leaves behind.

Name: provisional.

A Dependabot cargo pull request updates the root manifest and the root lock. This script plans a
refresh for such a pull request, or refreshes a checkout of its branch: it moves the physical
layer device pin to a release tag that pins the new link state tag, copies the root pins into the
nested manifests, refreshes the three locks, and verifies that only the three crate entries moved.

Usage:

    python3 .github/scripts/dependabot_locks.py plan --repository OWNER/REPO --pull-request N [--github-output FILE]
    python3 .github/scripts/dependabot_locks.py refresh --dir DIR --head SHA --base SHA
    python3 .github/scripts/dependabot_locks.py --selftest

`plan` uses `gh api` to read the pull request, its files, the compare range and the root manifest.
`refresh` runs no `gh`: it reads another repository's `Cargo.toml` from `raw.githubusercontent.com`
for a GitHub URL, and with `git show` for a `file://` URL.
"""

import argparse
import base64
import json
import re
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

CRATE_NAMES = ("ethernet_link_state", "ethernet_physical_layer_device", "memory_address_kinds")
ALLOWED_FILES = (
    "Cargo.toml",
    "Cargo.lock",
    "fuzz/Cargo.toml",
    "fuzz/Cargo.lock",
    "tests/qemu-smoke/Cargo.toml",
    "tests/qemu-smoke/Cargo.lock",
)
NESTED_MANIFESTS = ("fuzz/Cargo.toml", "tests/qemu-smoke/Cargo.toml")
LOCK_FILES = ("Cargo.lock", "fuzz/Cargo.lock", "tests/qemu-smoke/Cargo.lock")


def api(endpoint):
    """Run `gh api` for one endpoint and return the parsed JSON body."""
    result = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def repo_file(repository, path, ref):
    """Read a file from a repository at a ref through the GitHub contents API."""
    data = api(f"repos/{repository}/contents/{path}?ref={ref}")
    return base64.b64decode(data["content"]).decode("utf-8")


def pull_files(repository, number):
    """Every filename the pull request changes, following pages of 100."""
    names = []
    page = 1
    while True:
        batch = api(f"repos/{repository}/pulls/{number}/files?per_page=100&page={page}")
        names.extend(item["filename"] for item in batch)
        if len(batch) < 100:
            break
        page += 1
    return names


def refusal(pull, files, repository):
    """Return why the pull request is refused, or None when it may be refreshed."""
    if pull.get("user", {}).get("login") != "dependabot[bot]":
        return "the pull request is not opened by dependabot[bot]"
    if pull.get("state") != "open":
        return "the pull request is not open"
    head = pull.get("head", {})
    if head.get("repo", {}).get("full_name") != repository:
        return "the pull request head is in another repository"
    if not re.match(r"^dependabot/cargo/[A-Za-z0-9._/-]+$", head.get("ref", "")):
        return "the pull request branch is not a dependabot cargo branch"
    for name in files:
        if name not in ALLOWED_FILES:
            return f"the pull request changes {name}"
    return None


def parse_manifest(text):
    """Parse a Cargo manifest."""
    return tomllib.loads(text)


def dependencies(manifest):
    """The manifest's `[dependencies]` table."""
    return manifest.get("dependencies", {})


def git_pins(manifest):
    """The dependencies pinned by git with a tag or a rev."""
    pins = {}
    for name, dep in dependencies(manifest).items():
        if isinstance(dep, dict) and "git" in dep and ("tag" in dep or "rev" in dep):
            pins[name] = dep
    return pins


def pins_changed(base_manifest, head_manifest):
    """The names of git pins whose URL, tag or rev changed, or that were added or removed."""
    base = git_pins(base_manifest)
    head = git_pins(head_manifest)
    changed = []
    for name in sorted(set(base) | set(head)):
        if name not in base or name not in head:
            changed.append(name)
            continue
        before = base[name]
        after = head[name]
        if (
            before.get("git"),
            before.get("tag"),
            before.get("rev"),
        ) != (
            after.get("git"),
            after.get("tag"),
            after.get("rev"),
        ):
            changed.append(name)
    return changed


def version_key(tag):
    """A semver sort key for a release tag, or None when the tag does not parse."""
    match = re.match(
        r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$", tag
    )
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre = match.group(4)
    if pre is None:
        pre_key = (1,)
    else:
        parts = []
        for part in pre.split("."):
            if part.isdigit():
                parts.append((0, int(part), ""))
            else:
                parts.append((1, 0, part))
        pre_key = (0, tuple(parts))
    return (major, minor, patch, pre_key)


def repo_tags(url):
    """The repository's release tags, newest first, dropping tags that do not parse."""
    result = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", url], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"git ls-remote --tags {url} failed: {result.stderr.strip()}")
    tags = []
    for line in result.stdout.splitlines():
        if "\t" not in line:
            continue
        ref = line.split("\t", 1)[1]
        if not ref.startswith("refs/tags/"):
            continue
        tag = ref[len("refs/tags/") :]
        key = version_key(tag)
        if key is not None:
            tags.append((key, tag))
    tags.sort(key=lambda item: item[0], reverse=True)
    return [tag for _, tag in tags]


def repo_cargo(url, ref):
    """Parse another repository's Cargo.toml at a ref."""
    if url.startswith("file://"):
        path = url[len("file://") :]
        result = subprocess.run(
            ["git", "-C", path, "show", f"{ref}:Cargo.toml"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"git show {ref}:Cargo.toml in {url} failed: {result.stderr.strip()}"
            )
        return parse_manifest(result.stdout)
    match = re.match(r"^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise RuntimeError(f"unsupported git URL {url}")
    owner, repo = match.group(1), match.group(2)
    quoted_ref = urllib.parse.quote(ref, safe="")
    raw = f"https://raw.githubusercontent.com/{owner}/{repo}/{quoted_ref}/Cargo.toml"
    with urllib.request.urlopen(raw) as response:
        return parse_manifest(response.read().decode("utf-8"))


def package_version(url, ref):
    """The package version of another repository's Cargo.toml at a ref."""
    manifest = repo_cargo(url, ref)
    return manifest["package"]["version"]


def same_git(first, second):
    """Whether two git URLs name the same repository, ignoring a trailing `/` or `.git`."""

    def normalize(url):
        url = url.strip()
        while url.endswith("/"):
            url = url[:-1]
        if url.endswith(".git"):
            url = url[: -len(".git")]
        while url.endswith("/"):
            url = url[:-1]
        return url

    return normalize(first) == normalize(second)


def set_inline_dep(text, name, tag=None, version=None):
    """Replace `tag` (or `rev`) and `version` on an inline dependency line."""
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)"
        + re.escape(name)
        + r"(?P<eq>[ \t]*=[ \t]*\{)(?P<body>[^}\n]*)(?P<close>\}.*)$",
        re.M,
    )

    def replace(match):
        body = match.group("body")
        if tag is not None:
            if re.search(r'\btag\s*=\s*"[^"]*"', body):
                body = re.sub(r'\btag\s*=\s*"[^"]*"', f'tag = "{tag}"', body)
            elif re.search(r'\brev\s*=\s*"[^"]*"', body):
                body = re.sub(r'\brev\s*=\s*"[^"]*"', f'tag = "{tag}"', body)
            else:
                body = body.rstrip() + f', tag = "{tag}"'
        if version is not None and re.search(r'\bversion\s*=\s*"[^"]*"', body):
            body = re.sub(r'\bversion\s*=\s*"[^"]*"', f'version = "{version}"', body)
        return match.group("indent") + name + match.group("eq") + body + match.group("close")

    return pattern.sub(replace, text, count=1)


def set_table_dep(text, name, tag=None, version=None):
    """Replace `tag` (or `rev`) and `version` in a `[dependencies.<name>]` table."""
    header = re.search(r"^\[dependencies\." + re.escape(name) + r"\]\s*$", text, re.M)
    if not header:
        return text
    start = header.end()
    next_header = re.search(r"^\[", text[start:], re.M)
    end = start + next_header.start() if next_header else len(text)
    section = text[start:end]
    if tag is not None:
        if re.search(r"^[ \t]*tag[ \t]*=.*$", section, re.M):
            section = re.sub(
                r"^([ \t]*)tag[ \t]*=.*$",
                lambda m: f'{m.group(1)}tag = "{tag}"',
                section,
                count=1,
                flags=re.M,
            )
        elif re.search(r"^[ \t]*rev[ \t]*=.*$", section, re.M):
            section = re.sub(
                r"^([ \t]*)rev[ \t]*=.*$",
                lambda m: f'{m.group(1)}tag = "{tag}"',
                section,
                count=1,
                flags=re.M,
            )
    if version is not None and re.search(r"^[ \t]*version[ \t]*=.*$", section, re.M):
        section = re.sub(
            r"^([ \t]*)version[ \t]*=.*$",
            lambda m: f'{m.group(1)}version = "{version}"',
            section,
            count=1,
            flags=re.M,
        )
    return text[:start] + section + text[end:]


def set_dependency(text, name, tag=None, version=None):
    """Set a dependency in an inline line or in its own table."""
    if re.search(r"^[ \t]*" + re.escape(name) + r"[ \t]*=", text, re.M):
        return set_inline_dep(text, name, tag=tag, version=version)
    return set_table_dep(text, name, tag=tag, version=version)


def choose_phy_tag(tags, load, link_git, link_tag):
    """The first tag in the ordered list whose link-state pin matches, or None."""
    for tag in tags:
        manifest = load(tag)
        dep = dependencies(manifest).get("ethernet_link_state")
        if not isinstance(dep, dict):
            continue
        if dep.get("tag") == link_tag and same_git(dep.get("git", ""), link_git):
            return tag
    return None


def resolve_phy_tag(phy_pin, load, list_tags, link_git, link_tag):
    """Keep the head's physical layer device tag when it already pins the link tag."""
    tag = phy_pin.get("tag")
    if tag and choose_phy_tag([tag], load, link_git, link_tag) == tag:
        return tag
    return choose_phy_tag(list_tags(), load, link_git, link_tag)


def lock_packages(text):
    """The `[[package]]` entries of a Cargo.lock."""
    return tomllib.loads(text).get("package", [])


def source_matches(source, pin):
    """Whether a lock source matches a git pin's tag or rev and a 40-hex commit."""
    if not isinstance(source, str) or not isinstance(pin, dict):
        return False
    git = pin.get("git")
    if not git:
        return False
    if "tag" in pin:
        prefix = f"git+{git}?tag={pin['tag']}#"
    elif "rev" in pin:
        prefix = f"git+{git}?rev={pin['rev']}#"
    else:
        return False
    if not source.startswith(prefix):
        return False
    return re.fullmatch(r"[0-9a-f]{40}", source[len(prefix) :]) is not None


def lock_entries(text, name):
    """The lock packages with this name."""
    return [package for package in lock_packages(text) if package.get("name") == name]


def check_lock(text, lock_name, pins):
    """Require one entry for each pin, with a matching source."""
    for name in CRATE_NAMES:
        pin = pins.get(name)
        if not pin:
            raise RuntimeError(f"{name} has no pin for {lock_name}")
        entries = lock_entries(text, name)
        if len(entries) != 1:
            raise RuntimeError(f"{lock_name} holds {len(entries)} copies of {name}")
        source = entries[0].get("source")
        if not source_matches(source, pin):
            raise RuntimeError(
                f"{lock_name} has source {source!r} for {name}, expected "
                f"{pin.get('git')} at {pin.get('tag') or pin.get('rev')}"
            )
    return True


def entry_map(text):
    """Each lock package name mapped to its sorted (version, source) entries."""
    result = {}
    for package in lock_packages(text):
        result.setdefault(package.get("name"), []).append(
            (package.get("version"), package.get("source"))
        )
    return {
        name: sorted(entries, key=lambda item: (str(item[0]), str(item[1])))
        for name, entries in result.items()
    }


def plan(repository, pull_request, github_output):
    """Decide whether a pull request needs a refresh and write the plan outputs."""
    pull = api(f"repos/{repository}/pulls/{pull_request}")
    files = pull_files(repository, pull_request)
    reason = refusal(pull, files, repository)
    if reason is not None:
        print(f"dependabot-locks: skipping: {reason}")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as handle:
                handle.write("skipped=true\n")
        return 0
    again = api(f"repos/{repository}/pulls/{pull_request}")
    if again.get("head", {}).get("sha") != pull.get("head", {}).get("sha"):
        print("dependabot-locks: skipping: the head moved")
        return 0
    head = again["head"]["sha"]
    base_tip = again["base"]["sha"]
    compare = api(f"repos/{repository}/compare/{base_tip}...{head}")
    base = compare["merge_base_commit"]["sha"]
    base_manifest = parse_manifest(repo_file(repository, "Cargo.toml", base))
    head_manifest = parse_manifest(repo_file(repository, "Cargo.toml", head))
    changed = pins_changed(base_manifest, head_manifest)
    if not changed:
        print("dependabot-locks: skipping: no release-tag pin moved")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as handle:
                handle.write("skipped=true\n")
        return 0
    branch = again["head"]["ref"]
    print(
        f"dependabot-locks: plan {branch} {head} (base {base}): {', '.join(changed)}"
    )
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"head={head}\nbase={base}\nbranch={branch}\n")
    return 0


def git(directory, *args):
    """Run git in a directory and return the result."""
    return subprocess.run(
        ["git", "-C", directory, *args], capture_output=True, text=True
    )


def refresh(directory, head, base):
    """Refresh the pins and locks in a checkout of a Dependabot branch."""
    directory_path = Path(directory)
    result = git(directory, "rev-parse", "HEAD")
    if result.returncode != 0 or result.stdout.strip() != head:
        raise RuntimeError(f"{directory} is not at {head}")
    result = git(directory, "cat-file", "-e", f"{base}^{{commit}}")
    if result.returncode != 0:
        raise RuntimeError(f"{base} is not a commit in {directory}")

    base_text = git(directory, "show", f"{base}:Cargo.toml")
    if base_text.returncode != 0:
        raise RuntimeError(f"cannot read Cargo.toml at {base}: {base_text.stderr.strip()}")
    base_manifest = parse_manifest(base_text.stdout)
    root_path = directory_path / "Cargo.toml"
    head_text = root_path.read_text(encoding="utf-8")
    head_manifest = parse_manifest(head_text)
    changed = pins_changed(base_manifest, head_manifest)
    if not changed:
        print("dependabot-locks: no release-tag pin moved; nothing to do")
        return 0

    root_text = head_text
    head_deps = dependencies(head_manifest)

    if "ethernet_link_state" in changed:
        link_pin = head_deps.get("ethernet_link_state", {})
        link_tag = link_pin.get("tag")
        if not link_tag:
            raise RuntimeError("ethernet_link_state must be pinned by tag")
        link_git = link_pin.get("git", "")
        phy_pin = head_deps.get("ethernet_physical_layer_device", {})
        phy_git = phy_pin.get("git")
        if not phy_git:
            raise RuntimeError("ethernet_physical_layer_device must be pinned by git")
        chosen = resolve_phy_tag(
            phy_pin,
            lambda tag: repo_cargo(phy_git, tag),
            lambda: repo_tags(phy_git),
            link_git,
            link_tag,
        )
        if chosen is None:
            raise RuntimeError(
                "ethernet_physical_layer_device must move first: no release tag pins "
                f"ethernet_link_state at {link_tag}"
            )
        phy_manifest = repo_cargo(phy_git, chosen)
        phy_version = phy_manifest["package"]["version"]
        root_text = set_inline_dep(
            root_text,
            "ethernet_physical_layer_device",
            tag=chosen,
            version=phy_version,
        )
        link_version = package_version(link_git, link_tag)
        root_text = set_inline_dep(
            root_text, "ethernet_link_state", version=link_version
        )
    elif "ethernet_physical_layer_device" in changed:
        phy_pin = head_deps.get("ethernet_physical_layer_device", {})
        phy_git = phy_pin.get("git")
        reference = phy_pin.get("tag") or phy_pin.get("rev")
        if not phy_git or not reference:
            raise RuntimeError("ethernet_physical_layer_device must be pinned by git")
        phy_manifest = repo_cargo(phy_git, reference)
        link_dep = dependencies(phy_manifest).get("ethernet_link_state")
        link_tag = link_dep.get("tag") if isinstance(link_dep, dict) else None
        if not link_tag:
            raise RuntimeError(
                f"ethernet_physical_layer_device at {reference} does not pin "
                "ethernet_link_state by tag"
            )
        link_pin = head_deps.get("ethernet_link_state", {})
        link_git = link_pin.get("git", "")
        link_version = package_version(link_git, link_tag)
        root_text = set_inline_dep(
            root_text,
            "ethernet_link_state",
            tag=link_tag,
            version=link_version,
        )
        if "tag" in phy_pin:
            phy_version = phy_manifest.get("package", {}).get("version")
            if phy_version:
                root_text = set_inline_dep(
                    root_text,
                    "ethernet_physical_layer_device",
                    version=phy_version,
                )

    if "memory_address_kinds" in changed:
        memory_pin = head_deps.get("memory_address_kinds", {})
        memory_tag = memory_pin.get("tag")
        if not memory_tag:
            raise RuntimeError("memory_address_kinds must be pinned by tag")
        memory_version = package_version(memory_pin.get("git", ""), memory_tag)
        root_text = set_inline_dep(
            root_text, "memory_address_kinds", version=memory_version
        )

    if root_text != head_text:
        root_path.write_text(root_text, encoding="utf-8")
    root_manifest = parse_manifest(root_text)

    nested_manifests = {}
    root_pins = git_pins(root_manifest)
    for relative in NESTED_MANIFESTS:
        path = directory_path / relative
        text = path.read_text(encoding="utf-8")
        manifest = parse_manifest(text)
        new_text = text
        for name, dep in dependencies(manifest).items():
            if not isinstance(dep, dict):
                continue
            if "git" not in dep or not ("tag" in dep or "rev" in dep):
                continue
            root_pin = root_pins.get(name)
            if not root_pin or "tag" not in root_pin:
                continue
            if not same_git(dep["git"], root_pin.get("git", "")):
                continue
            version = None
            if "version" in dep and "version" in root_pin:
                version = root_pin["version"]
            new_text = set_dependency(
                new_text, name, tag=root_pin["tag"], version=version
            )
        if new_text != text:
            path.write_text(new_text, encoding="utf-8")
            manifest = parse_manifest(new_text)
        nested_manifests[relative] = manifest

    before_locks = {
        relative: (directory_path / relative).read_text(encoding="utf-8")
        for relative in LOCK_FILES
    }
    for manifest_path in ("Cargo.toml",) + NESTED_MANIFESTS:
        result = subprocess.run(
            [
                "cargo",
                "metadata",
                "--manifest-path",
                manifest_path,
                "--format-version",
                "1",
            ],
            cwd=directory,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-10:])
            raise RuntimeError(f"cargo metadata failed for {manifest_path}:\n{tail}")

    for manifest_path in ("Cargo.toml",) + NESTED_MANIFESTS:
        result = subprocess.run(
            [
                "cargo",
                "metadata",
                "--locked",
                "--manifest-path",
                manifest_path,
                "--format-version",
                "1",
            ],
            cwd=directory,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-10:])
            raise RuntimeError(
                f"cargo metadata --locked failed for {manifest_path}:\n{tail}"
            )

    after_locks = {
        relative: (directory_path / relative).read_text(encoding="utf-8")
        for relative in LOCK_FILES
    }
    for relative in LOCK_FILES:
        if relative == "Cargo.lock":
            pins = {name: root_pins.get(name) for name in CRATE_NAMES}
        else:
            nested_relative = relative[: -len(".lock")] + ".toml"
            nested_pins = git_pins(nested_manifests[nested_relative])
            pins = {
                "ethernet_link_state": root_pins.get("ethernet_link_state"),
                "ethernet_physical_layer_device": root_pins.get(
                    "ethernet_physical_layer_device"
                ),
                "memory_address_kinds": nested_pins.get("memory_address_kinds"),
            }
        check_lock(after_locks[relative], relative, pins)

    for relative in LOCK_FILES:
        before = entry_map(before_locks[relative])
        after = entry_map(after_locks[relative])
        for name in sorted(set(before) | set(after)):
            if before.get(name) != after.get(name) and name not in CRATE_NAMES:
                raise RuntimeError(f"cargo metadata changed {name} in {relative}; stop")

    print(f"dependabot-locks: refreshed the pins and the locks in {directory}")
    return 0


def selftest():
    """Run the offline self-test cases."""
    count = 0

    def ok(condition, label):
        nonlocal count
        if not condition:
            raise AssertionError(label)
        count += 1

    def raises(function):
        try:
            function()
        except Exception:
            return True
        return False

    repository = "partsfoundry/e1000e_ethernet"
    good_pull = {
        "user": {"login": "dependabot[bot]"},
        "state": "open",
        "head": {
            "repo": {"full_name": repository},
            "ref": "dependabot/cargo/ethernet_link_state-0.1.0-pre.2",
        },
    }
    good_files = list(ALLOWED_FILES)
    ok(refusal(good_pull, good_files, repository) is None, "accepts a cargo pull request")
    other_author = {**good_pull, "user": {"login": "someone"}}
    ok(refusal(other_author, good_files, repository) is not None, "refuses another author")
    closed = {**good_pull, "state": "closed"}
    ok(refusal(closed, good_files, repository) is not None, "refuses a closed pull request")
    other_repo = {
        **good_pull,
        "head": {**good_pull["head"], "repo": {"full_name": "someone/e1000e_ethernet"}},
    }
    ok(refusal(other_repo, good_files, repository) is not None, "refuses another head repository")
    actions_branch = {
        **good_pull,
        "head": {**good_pull["head"], "ref": "dependabot/github_actions/actions/checkout-abc"},
    }
    ok(refusal(actions_branch, good_files, repository) is not None, "refuses an actions branch")
    ok(
        refusal(good_pull, good_files + [".cargo/config.toml"], repository) is not None,
        "refuses a file outside the six",
    )

    ordered = ["v0.1.0-pre.2", "v0.1.0-pre.10", "v0.1.0", "v0.2.0-pre.1", "v0.2.0"]
    keys = [version_key(tag) for tag in ordered]
    ok(
        all(keys[i] is not None and keys[i] < keys[i + 1] for i in range(len(keys) - 1)),
        "orders release tags",
    )
    ok(version_key("nightly") is None, "returns None for nightly")

    link_url = "https://github.com/partsfoundry/ethernet_link_state"
    phy_url = "https://github.com/partsfoundry/ethernet_physical_layer_device"
    base_manifest = {
        "dependencies": {
            "ethernet_link_state": {"git": link_url, "tag": "v0.1.0-pre.1", "version": "0.1.0-pre.1"},
            "ethernet_physical_layer_device": {"git": phy_url, "rev": "a" * 40, "version": "0.1.0-pre.1"},
        }
    }
    tag_changed = {
        "dependencies": {
            "ethernet_link_state": {"git": link_url, "tag": "v0.1.0-pre.2", "version": "0.1.0-pre.1"},
            "ethernet_physical_layer_device": {"git": phy_url, "rev": "a" * 40, "version": "0.1.0-pre.1"},
        }
    }
    ok(pins_changed(base_manifest, tag_changed) == ["ethernet_link_state"], "reports a tag change")
    rev_changed = {
        "dependencies": {
            "ethernet_link_state": {"git": link_url, "tag": "v0.1.0-pre.1", "version": "0.1.0-pre.1"},
            "ethernet_physical_layer_device": {"git": phy_url, "rev": "b" * 40, "version": "0.1.0-pre.1"},
        }
    }
    ok(
        pins_changed(base_manifest, rev_changed) == ["ethernet_physical_layer_device"],
        "reports a rev change",
    )
    version_only = {
        "dependencies": {
            "ethernet_link_state": {"git": link_url, "tag": "v0.1.0-pre.1", "version": "0.9.9"},
            "ethernet_physical_layer_device": {"git": phy_url, "rev": "a" * 40, "version": "0.1.0-pre.1"},
        }
    }
    ok(pins_changed(base_manifest, version_only) == [], "ignores a version-only change")
    added = {
        "dependencies": {
            **base_manifest["dependencies"],
            "memory_address_kinds": {
                "git": "https://github.com/partsfoundry/memory_address_kinds",
                "tag": "v0.1.0-pre.1",
            },
        }
    }
    ok(pins_changed(base_manifest, added) == ["memory_address_kinds"], "reports an added pin")

    inline = (
        "[dependencies]\n"
        'ethernet_link_state = { version = "0.1.0-pre.1", git = "https://example/link", '
        'tag = "v0.1.0-pre.1" }\n'
        'ethernet_physical_layer_device = { version = "0.1.0-pre.1", git = "https://example/phy", '
        'rev = "11ede980509bc0f3c9327f87ef9edb7386b5bf76" }\n'
    )
    inline_out = set_inline_dep(
        inline,
        "ethernet_link_state",
        tag="v0.1.0-pre.2",
        version="0.1.0-pre.2",
    )
    ok(
        inline_out
        == (
            "[dependencies]\n"
            'ethernet_link_state = { version = "0.1.0-pre.2", git = "https://example/link", '
            'tag = "v0.1.0-pre.2" }\n'
            'ethernet_physical_layer_device = { version = "0.1.0-pre.1", git = "https://example/phy", '
            'rev = "11ede980509bc0f3c9327f87ef9edb7386b5bf76" }\n'
        ),
        "replaces tag and version inline",
    )
    inline_rev = set_inline_dep(
        inline,
        "ethernet_physical_layer_device",
        tag="v0.1.0-pre.2",
        version="0.1.0-pre.2",
    )
    ok(
        inline_rev
        == (
            "[dependencies]\n"
            'ethernet_link_state = { version = "0.1.0-pre.1", git = "https://example/link", '
            'tag = "v0.1.0-pre.1" }\n'
            'ethernet_physical_layer_device = { version = "0.1.0-pre.2", git = "https://example/phy", '
            'tag = "v0.1.0-pre.2" }\n'
        ),
        "replaces rev with tag inline",
    )

    table = (
        "[dependencies.memory_address_kinds]\n"
        'git = "https://github.com/partsfoundry/memory_address_kinds"\n'
        'tag = "v0.1.0-pre.1"\n'
        "\n"
        "[dependencies.e1000e_ethernet]\n"
        'path = ".."\n'
    )
    table_out = set_table_dep(table, "memory_address_kinds", tag="v0.1.0-pre.2")
    ok(
        'tag = "v0.1.0-pre.2"' in table_out
        and 'tag = "v0.1.0-pre.1"' not in table_out
        and '[dependencies.e1000e_ethernet]\npath = ".."\n' in table_out,
        "replaces the table tag and leaves the other table",
    )

    lock = (
        "version = 4\n"
        "\n"
        "[[package]]\n"
        'name = "ethernet_link_state"\n'
        'version = "0.1.0-pre.1"\n'
        'source = "git+https://github.com/partsfoundry/ethernet_link_state?tag=v0.1.0-pre.1'
        '#d608c86cd4e83bc9c24069e0b15bbb4b4295e133"\n'
        "\n"
        "[[package]]\n"
        'name = "ethernet_physical_layer_device"\n'
        'version = "0.1.0-pre.1"\n'
        'source = "git+https://github.com/partsfoundry/ethernet_physical_layer_device?rev='
        '11ede980509bc0f3c9327f87ef9edb7386b5bf76'
        '#11ede980509bc0f3c9327f87ef9edb7386b5bf76"\n'
        "\n"
        "[[package]]\n"
        'name = "memory_address_kinds"\n'
        'version = "0.1.0-pre.1"\n'
        'source = "git+https://github.com/partsfoundry/memory_address_kinds?tag=v0.1.0-pre.1'
        '#708ac40ed8bbff77d27d8727938f4d90e5e0404d"\n'
    )
    pins = {
        "ethernet_link_state": {"git": link_url, "tag": "v0.1.0-pre.1"},
        "ethernet_physical_layer_device": {
            "git": phy_url,
            "rev": "11ede980509bc0f3c9327f87ef9edb7386b5bf76",
        },
        "memory_address_kinds": {
            "git": "https://github.com/partsfoundry/memory_address_kinds",
            "tag": "v0.1.0-pre.1",
        },
    }
    ok(check_lock(lock, "Cargo.lock", pins) is True, "accepts one matching lock entry")
    duplicate = (
        lock
        + "\n[[package]]\n"
        'name = "ethernet_link_state"\n'
        'version = "0.1.0-pre.2"\n'
        'source = "git+https://github.com/partsfoundry/ethernet_link_state?tag=v0.1.0-pre.2'
        '#0000000000000000000000000000000000000000"\n'
    )
    ok(
        raises(lambda: check_lock(duplicate, "Cargo.lock", pins)),
        "refuses two copies in a lock",
    )
    wrong_tag = lock.replace(
        "?tag=v0.1.0-pre.1#d608", "?tag=v0.1.0-pre.9#d608"
    )
    ok(
        raises(lambda: check_lock(wrong_tag, "Cargo.lock", pins)),
        "refuses a lock source naming another tag",
    )

    phy_tags = ["v0.2.0", "v0.1.0", "v0.0.9"]
    phy_manifests = {
        "v0.2.0": {
            "dependencies": {
                "ethernet_link_state": {
                    "git": link_url + "/",
                    "tag": "v0.1.0-pre.1",
                }
            }
        },
        "v0.1.0": {
            "dependencies": {
                "ethernet_link_state": {
                    "git": link_url + ".git",
                    "tag": "v0.1.0-pre.1",
                }
            }
        },
        "v0.0.9": {
            "dependencies": {
                "ethernet_link_state": {
                    "git": link_url,
                    "tag": "v0.1.0-pre.0",
                }
            }
        },
    }
    ok(
        choose_phy_tag(
            phy_tags,
            lambda tag: phy_manifests[tag],
            link_url,
            "v0.1.0-pre.1",
        )
        == "v0.2.0",
        "picks the newest tag that pins the link tag",
    )
    ok(
        choose_phy_tag(
            phy_tags,
            lambda tag: phy_manifests[tag],
            link_url,
            "v9.9.9",
        )
        is None,
        "returns None when no tag pins the link tag",
    )
    load_phy = lambda tag: phy_manifests[tag]
    list_phy_tags = lambda: phy_tags
    ok(
        resolve_phy_tag(
            {"tag": "v0.1.0"},
            load_phy,
            list_phy_tags,
            link_url,
            "v0.1.0-pre.1",
        )
        == "v0.1.0",
        "keeps the head's tag when it pins the link tag",
    )
    ok(
        resolve_phy_tag(
            {"rev": "a" * 40},
            load_phy,
            list_phy_tags,
            link_url,
            "v0.1.0-pre.1",
        )
        == "v0.2.0",
        "returns the newest matching tag when the pin is a rev",
    )
    ok(
        resolve_phy_tag(
            {"tag": "v0.0.9"},
            load_phy,
            list_phy_tags,
            link_url,
            "v0.1.0-pre.1",
        )
        == "v0.2.0",
        "returns the newest matching tag when the head's tag does not match",
    )
    ok(
        resolve_phy_tag(
            {"rev": "a" * 40},
            load_phy,
            list_phy_tags,
            link_url,
            "v9.9.9",
        )
        is None,
        "returns None when no tag matches",
    )

    print(f"dependabot-locks selftest: {count} cases pass")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Refresh the pins and locks of a Dependabot cargo pull request."
    )
    parser.add_argument("--selftest", action="store_true", help="run the offline self-test")
    subparsers = parser.add_subparsers(dest="command")
    plan_parser = subparsers.add_parser("plan", help="plan a refresh for a pull request")
    plan_parser.add_argument("--repository", required=True)
    plan_parser.add_argument("--pull-request", required=True, type=int)
    plan_parser.add_argument("--github-output")
    refresh_parser = subparsers.add_parser("refresh", help="refresh a checkout")
    refresh_parser.add_argument("--dir", required=True)
    refresh_parser.add_argument("--head", required=True)
    refresh_parser.add_argument("--base", required=True)
    args = parser.parse_args(argv)
    try:
        if args.selftest:
            return selftest()
        if args.command == "plan":
            return plan(args.repository, args.pull_request, args.github_output)
        if args.command == "refresh":
            return refresh(args.dir, args.head, args.base)
    except Exception as exc:
        print(f"dependabot-locks: {exc}", file=sys.stderr)
        return 1
    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
