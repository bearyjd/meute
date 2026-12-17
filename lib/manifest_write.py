"""Every command that writes a manifest or state/tickets.yaml.

lib/manifest.py is the reader and the CLI; this is the machine-write path
behind `meute discover` (add-repo), `meute image bump` (set-image-digest),
`meute promote` (add-ticket) and the runner's mark-delivered. Kept apart so
the code that can alter repos.local.yaml is one short file with one rule
running through it: refuse repos.yaml, validate the document as it WILL be,
back the old one up, then write. Nothing here touches state/stages -- that
row is the runner's to advance.

Imported by manifest.py for its COMMANDS table, after every name imported
below exists there; import manifest first, never this module on its own.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil

import yaml

from manifest import (
    IMAGE_DIGEST,
    SAFE_NAME,
    VALID_SLOTS,
    ManifestError,
    build_queue,
    checked_projects,
    checked_ticket,
    checked_tasks,
    checked_tiers,
    expand,
    load,
    merged_policy,
    repo_root,
    tickets_path,
)


def refuse_tracked_manifest(command: str, manifest: str) -> None:
    """Every machine writer of a manifest shares one refusal, so none can forget it.

    By identity, not by name: open() follows a symlink, so a link with any
    other basename pointing at repos.yaml would have passed a name check,
    written the tracked file through it, and left the backup beside the
    alias. Two tests, either refuses: the resolved path is called repos.yaml,
    or it is the same inode as this checkout's repos.yaml.
    """
    real = os.path.realpath(manifest)
    tracked = os.path.join(repo_root(manifest), "repos.yaml")
    same_inode = (os.path.exists(real) and os.path.exists(tracked)
                  and os.path.samefile(real, tracked))
    if os.path.basename(real) == "repos.yaml" or same_inode:
        alias = f" ({manifest} resolves to {real})" if real != os.path.abspath(manifest) else ""
        raise ManifestError(
            f"{command}: refusing to write repos.yaml{alias} (tracked schema doc, hand-commented). "
            "Create repos.local.yaml first -- e.g. `cp repos.yaml repos.local.yaml` -- "
            "it's gitignored, so no PR is needed for what you add to it.")


LOCAL_MANIFEST = "repos.local.yaml"


def seed_missing_local(manifest: str) -> str | None:
    """The text a repos.local.yaml that does not exist yet starts from, else None.

    It starts as a copy of the tracked repos.yaml: the same file the refusal
    above tells a person to `cp`. Only the one place such a file belongs
    qualifies: `manifest` is named repos.local.yaml, nothing is there (not even
    a dangling link), and it sits beside this checkout's repos.yaml. Anything
    else returns None and the caller's own error stands.
    """
    root = repo_root(manifest)
    tracked = os.path.join(root, "repos.yaml")
    here = os.path.dirname(os.path.abspath(manifest))
    if (os.path.basename(manifest) != LOCAL_MANIFEST or os.path.lexists(manifest)
            or not os.path.isfile(tracked) or not os.path.isdir(here)
            or not os.path.samefile(here, root)):
        return None
    with open(tracked, "r", encoding="utf-8", newline="") as handle:
        return handle.read()


def validate_merged(new_data: dict, root: str) -> None:
    """The *merged* document, the same way `validate` does, before touching disk.

    A bad payload must never leave the real file corrupt or half-written.
    """
    tiers = checked_tiers(new_data)
    tasks = checked_tasks(new_data, tiers, root)
    checked_projects(new_data, "repos", tasks, root)
    merged_policy(new_data)
    for slot in VALID_SLOTS:
        build_queue(new_data, slot, root)


def replace_atomically(path: str, write, mode_from: str | None = None) -> None:
    """Write a dot-prefixed temp beside `path`, fsync, then rename over it.

    A crash or full disk mid-write must leave the old file whole, never an
    empty or half-dumped one every following fire dies on (R12). The temp
    name `.<basename>.<pid>.tmp` matches the `.repos.local.*` gitignore rule.
    The mode is kept from `path`, or taken from `mode_from` when `path` is
    new, so a first backup of a 0600 manifest is 0600, not the umask default.
    The parent directory is fsynced after the rename so the new entry, not
    the old one, is what survives a power loss.
    """
    directory = os.path.dirname(path) or "."
    temp = os.path.join(directory, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        mode_source = path if os.path.exists(path) else mode_from
        if mode_source is not None:
            shutil.copymode(mode_source, temp)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_with_backup(manifest: str, new_data: dict) -> None:
    """The resolved file is what changes, so the backup sits beside it, not beside a link."""
    target = os.path.realpath(manifest)
    with open(target, "r", encoding="utf-8") as handle:
        original = handle.read()
    replace_atomically(f"{target}.bak", lambda handle: handle.write(original), mode_from=target)
    replace_atomically(target, lambda handle: yaml.safe_dump(
        new_data, handle, sort_keys=False, default_flow_style=False))


def find_project(data: dict, repo_name: str) -> tuple:
    """(section, entry) for a name, from the raw document. Unknown is an error."""
    for key in ("repos", "community"):
        for project in data.get(key) or []:
            if isinstance(project, dict) and project.get("name") == repo_name:
                return key, project
    raise ManifestError(f"unknown repo {repo_name!r} - not in the manifest")


def cmd_add_repo(args: list) -> int:
    """Append one repo to a personal manifest. Refuses to touch repos.yaml.

    repos.yaml is the tracked schema doc, hand-written and commented; PyYAML
    cannot round-trip it without destroying those comments (see
    load_machine_tickets's docstring for the same reasoning applied to
    tickets). repos.local.yaml is gitignored and already machine-editable --
    that split is exactly why this command exists as a separate path instead
    of extending add-ticket.
    """
    manifest, payload = args[0], args[1]
    refuse_tracked_manifest("add-repo", manifest)
    root = repo_root(manifest)

    try:
        fields = json.loads(payload)
    except json.JSONDecodeError as error:
        raise ManifestError(f"add-repo: payload is not valid JSON: {error}") from error
    if not isinstance(fields, dict):
        raise ManifestError("add-repo: payload must be a JSON object")
    name = fields.get("name")
    if not name or not SAFE_NAME.match(str(name)):
        raise ManifestError(f"add-repo: name {name!r} must match {SAFE_NAME.pattern}")
    if not fields.get("path"):
        raise ManifestError("add-repo: path is required")
    if not fields.get("spec"):
        raise ManifestError("add-repo: spec is required (one line, injected into every prompt)")

    data = load(manifest)
    new_path = expand(str(fields["path"]))
    for key in ("triage", "repos", "community"):
        for project in data.get(key) or []:
            if not isinstance(project, dict):
                continue
            if project.get("name") == name:
                raise ManifestError(f"add-repo: name {name!r} is already configured under {key}")
            # A triage entry's path is only a working directory, not an enrollment.
            if key != "triage" and project.get("path") and expand(str(project["path"])) == new_path:
                raise ManifestError(
                    f"add-repo: path {new_path!r} is already configured as "
                    f"{project.get('name')!r} under {key}")

    new_project = {"name": name, "path": fields["path"], "spec": fields["spec"]}
    if fields.get("default_branch"):
        new_project["default_branch"] = fields["default_branch"]
    new_project["tasks"] = list(fields.get("tasks") or [])

    new_data = {**data, "repos": list(data.get("repos") or []) + [new_project]}
    validate_merged(new_data, root)
    write_with_backup(manifest, new_data)
    print(name)
    return 0


def cmd_set_image_digest(args: list) -> int:
    """Pin one repo's image.digest. The only writer of that field.

    Reads the document raw rather than validated: the manifest that needs
    this is, by rule 1, exactly one that does not validate yet -- the tag is
    set and the digest is not. What must validate is the result.
    """
    manifest, repo_name, digest = args[0], args[1], args[2]
    refuse_tracked_manifest("set-image-digest", manifest)
    if not IMAGE_DIGEST.match(digest):
        raise ManifestError(f"set-image-digest: {digest!r} is not a sha256 digest")
    root = repo_root(manifest)
    data = load(manifest)
    section, project = find_project(data, repo_name)
    image = project.get("image") if isinstance(project.get("image"), dict) else {}
    if not image.get("tag"):
        raise ManifestError(
            f"set-image-digest: {repo_name} has no image.tag - the digest pins a tag; "
            f"set image.tag (Atelier's agent-{repo_name}:g<sha>) first")
    updated = {**project, "image": {**image, "digest": digest}}
    new_data = {**data, section: [updated if p is project else p for p in data[section]]}
    validate_merged(new_data, root)
    write_with_backup(manifest, new_data)
    print(digest)
    return 0


def derive_ticket_id(repo: str, existing: list) -> str:
    """<INITIALS>-<n>, continuing from the highest n already used for this repo."""
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", repo) if p]
    initials = "".join(p[0] for p in parts[:2]).upper() if len(parts) > 1 else repo[:2].upper()
    highest = 0
    for ticket in existing:
        match = re.search(r"(\d+)$", str(ticket.get("id", "")))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"{initials}-{highest + 1}"


def cmd_add_ticket(args: list) -> int:
    """Append one machine-written ticket. Never touches repos.yaml."""
    manifest, repo_name, payload = args[0], args[1], args[2]
    root = repo_root(manifest)
    data = load(manifest)
    tasks = checked_tasks(data, checked_tiers(data), root)

    project = None
    for key in ("repos", "community"):
        for candidate in checked_projects(data, key, tasks, root):
            if candidate["name"] == repo_name:
                project = candidate
    if project is None:
        raise ManifestError(f"unknown repo {repo_name!r} - not in repos.yaml")

    try:
        ticket = json.loads(payload)
    except json.JSONDecodeError as error:
        raise ManifestError(f"add-ticket: payload is not valid JSON: {error}") from error
    if not isinstance(ticket, dict) or not ticket.get("title"):
        raise ManifestError("add-ticket: ticket needs at least a title")

    path = tickets_path(root)
    stored = {}
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as handle:
            stored = yaml.safe_load(handle) or {}
    tickets = stored.get("tickets") or {}
    existing = list(tickets.get(repo_name) or [])

    known = existing + list(project.get("tickets") or [])
    if not ticket.get("id"):
        ticket["id"] = derive_ticket_id(repo_name, known)
    if str(ticket["id"]) in {str(t.get("id")) for t in known}:
        raise ManifestError(f"ticket id {ticket['id']!r} already exists for {repo_name}")
    ticket.setdefault("specced", True)
    # The same gate the reader applies (with_machine_tickets), so a ticket
    # this writes can never be one every following slot refuses to load.
    checked_ticket(f"add-ticket[{repo_name}][{ticket['id']}]", ticket)

    updated = {**stored, "tickets": {**tickets, repo_name: existing + [ticket]}}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("# Tickets written by `meute promote`. Machine-owned - edit repos.yaml\n"
                     "# for hand-authored tickets instead; this file is rewritten wholesale.\n")
        yaml.safe_dump(updated, handle, sort_keys=False, default_flow_style=False)
    print(ticket["id"])
    return 0


def cmd_mark_delivered(args: list) -> int:
    """Retire a machine-written ticket once tier 3 has produced a branch for it.

    Without this a ticket stays `specced: true` forever and every weekly slot
    re-drafts work that is already sitting on a branch awaiting review.
    Hand-written tickets in repos.yaml are left alone -- that file is yours.
    """
    manifest, repo_name, ticket_id, branch = args[0], args[1], args[2], args[3]
    root = repo_root(manifest)
    path = tickets_path(root)
    if not os.path.isfile(path):
        return 0
    with open(path, "r", encoding="utf-8") as handle:
        stored = yaml.safe_load(handle) or {}
    tickets = stored.get("tickets") or {}
    entries = tickets.get(repo_name) or []
    found = False
    updated = []
    for ticket in entries:
        if str(ticket.get("id")) == str(ticket_id) and ticket.get("specced"):
            ticket = {**ticket, "specced": False,
                      "delivered_branch": branch,
                      "delivered": datetime.date.today().isoformat()}
            found = True
        updated.append(ticket)
    if not found:
        return 0
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("# Tickets written by `meute promote`. Machine-owned - edit repos.yaml\n"
                     "# for hand-authored tickets instead; this file is rewritten wholesale.\n")
        yaml.safe_dump({**stored, "tickets": {**tickets, repo_name: updated}},
                       handle, sort_keys=False, default_flow_style=False)
    finish_stage_row(root, f"{repo_name}/{ticket_id}")
    print(ticket_id)
    return 0


def finish_stage_row(root: str, key: str) -> None:
    """A retired ticket's live state/stages row becomes `done`.

    Otherwise the row names a ticket that is no longer specced, and no queue
    will ever consume it. Writes under the same flock and by the same
    temp-and-rename as lib/state.sh, so a runner writing another row at the
    same moment loses nothing. No stages file, no such row, or a row already
    `done`: nothing to do. A row that is not readable is left for the queue
    builder to refuse.
    """
    path = os.path.join(root, "state", "stages")
    if not os.path.isfile(path):
        return
    import fcntl
    import tempfile
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().split("\n")
        changed = False
        for index, line in enumerate(lines):
            fields = line.split("\t")
            if fields[0] == key and len(fields) > 1 and fields[1] not in ("done", ""):
                fields[1] = "done"
                lines[index] = "\t".join(fields)
                changed = True
        if not changed:
            return
        handle_fd, tmp = tempfile.mkstemp(prefix=".kv.", dir=os.path.dirname(path))
        with os.fdopen(handle_fd, "w", encoding="utf-8") as out:
            out.write("\n".join(lines))
        os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, path)
