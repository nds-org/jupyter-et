#!/usr/bin/env python3
# Copyright (c) 2019 Steven R. Brandt, and Roland Haas
#
# Distributed under the LGPL
#
# Run periodically (see crontab.txt) to flag accounts that haven't logged in
# for STALE_DAYS. This never deletes anything itself: it only maintains
# pending_deletion.txt and sends a Telegram message about accounts newly
# added to it in this run. Run delete_flagged_users.py separately to
# actually remove them.
#
# Also flags a second, riskier category: home directories that predate
# user_registry.txt entirely (so we have no login history at all for them)
# but whose files haven't been touched in LEGACY_STALE_DAYS. These are
# recorded with an empty email field, since we never captured one for them
# -- delete_flagged_users.py can't produce a whitelist hash for those.
#
# pending_deletion.txt is capped at MAX_PENDING: every run, we re-rank *all*
# currently-eligible candidates by staleness (oldest activity first) and
# keep only the most-stale MAX_PENDING overall, replacing the file's
# content each time (not appending) -- so it never grows without bound the
# way an append-forever design would. We only Telegram-notify about entries
# that are newly part of that top set, not ones that were already pending
# last run, so you don't get re-alerted nightly about the same backlog.
import datetime
import os
import shlex
import subprocess

REGISTRY = "/home/user_registry.txt"
EXEMPT = "/home/cleanup_exempt.txt"
PENDING = "/home/pending_deletion.txt"
HOME_DIR = "/home"
STALE_DAYS = int(os.environ.get("STALE_DAYS", "90"))
LEGACY_STALE_DAYS = int(os.environ.get("LEGACY_STALE_DAYS", "365"))
MAX_PENDING = int(os.environ.get("MAX_PENDING", "3"))
# Safety floor for small/pilot deployments: don't flag anything at all if
# there aren't at least this many real user accounts yet.
MIN_TOTAL_USERS = int(os.environ.get("MIN_TOTAL_USERS", "20"))


def read_registry():
    entries = {}
    if os.path.exists(REGISTRY):
        with open(REGISTRY) as fd:
            for line in fd:
                line = line.strip()
                if not line:
                    continue
                parts = line.split(":", 2)
                if len(parts) == 3:
                    entries[parts[0]] = (parts[1], parts[2])
    return entries


def read_names(path):
    names = set()
    if os.path.exists(path):
        with open(path) as fd:
            for line in fd:
                line = line.strip()
                if line and not line.startswith("#"):
                    names.add(line)
    return names


def pending_usernames():
    names = set()
    if os.path.exists(PENDING):
        with open(PENDING) as fd:
            for line in fd:
                line = line.strip()
                if line:
                    names.add(line.split(":", 1)[0])
    return names


def is_user_home(name):
    path = os.path.join(HOME_DIR, name)
    return os.path.isdir(path) and os.path.exists(os.path.join(path, ".bashrc"))


def count_real_users():
    try:
        names = os.listdir(HOME_DIR)
    except OSError:
        return 0
    return sum(1 for name in names if is_user_home(name))


def scan_home_activity(path, threshold_ts):
    # Only real file mtimes count as "activity" -- directory mtimes reflect
    # entry add/remove/rename, not content changes, and would dominate here
    # (e.g. right after creating the home dir) even if every file inside is
    # actually old.
    #
    # We don't need the *exact* most-recent mtime for an account that's
    # still active -- only proof that it's not stale -- so bail out the
    # moment we see any file at or after threshold_ts instead of walking
    # the rest of what can be a large tutorial checkout. Full home-dir
    # scans across everyone every run (rather than skipping already-flagged
    # accounts forever, as an earlier version of this script did) is what
    # lets a reactivated account naturally drop back out of "eligible" --
    # this early exit is what keeps that affordable at scale.
    latest = None
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                m = os.path.getmtime(os.path.join(root, f))
            except OSError:
                continue
            if m >= threshold_ts:
                return False, None
            if latest is None or m > latest:
                latest = m
    if latest is None:
        # No files at all -- fall back to the directory's own mtime.
        latest = os.path.getmtime(path)
    return latest < threshold_ts, latest


def find_legacy_stale_users(registry, exempt):
    threshold = datetime.datetime.utcnow() - datetime.timedelta(
        days=LEGACY_STALE_DAYS
    )
    threshold_ts = threshold.timestamp()
    candidates = []
    try:
        names = os.listdir(HOME_DIR)
    except OSError:
        return candidates
    for name in names:
        if name in registry or name in exempt:
            continue
        if not is_user_home(name):
            continue
        try:
            is_stale, latest = scan_home_activity(
                os.path.join(HOME_DIR, name), threshold_ts
            )
        except OSError:
            continue
        if is_stale:
            last_activity = datetime.datetime.utcfromtimestamp(latest)
            candidates.append((name, "", last_activity.isoformat()))
    return candidates


def find_all_eligible(registry, exempt):
    threshold = datetime.datetime.utcnow() - datetime.timedelta(days=STALE_DAYS)
    eligible = []
    for username, (email, last_login_iso) in registry.items():
        if username in exempt:
            continue
        try:
            last_login = datetime.datetime.fromisoformat(last_login_iso)
        except ValueError:
            continue
        if last_login < threshold:
            eligible.append((username, email, last_login_iso))

    eligible.extend(find_legacy_stale_users(registry, exempt))
    return eligible


def notify(message):
    print(message, flush=True)
    # "su -" (login shell) sets HOME from notify's passwd entry, so
    # telegram-send resolves its usual ~/.config/telegram-send.conf on its
    # own -- no --config flag needed. -s overrides notify's nologin shell
    # just for running this one command.
    cmd = f"telegram-send {shlex.quote(message)}"
    result = subprocess.run(["su", "-s", "/bin/sh", "-", "notify", "-c", cmd])
    if result.returncode != 0:
        print(f"telegram-send failed (rc={result.returncode})")


def main():
    if count_real_users() <= MIN_TOTAL_USERS:
        print(
            f"Only {count_real_users()} real user(s), at or below "
            f"MIN_TOTAL_USERS ({MIN_TOTAL_USERS}) -- doing nothing"
        )
        return

    registry = read_registry()
    exempt = read_names(EXEMPT)
    previously_pending = pending_usernames()

    eligible = find_all_eligible(registry, exempt)
    # Most-stale (oldest timestamp) first.
    eligible.sort(key=lambda e: e[2])
    top = eligible[:MAX_PENDING]

    with open(PENDING, "w") as fd:
        for username, email, last_login_iso in top:
            fd.write(f"{username}:{email}:{last_login_iso}\n")
    os.chmod(PENDING, 0o0600)

    newly_flagged = [e for e in top if e[0] not in previously_pending]
    if not newly_flagged:
        print("No newly-stale accounts found")
        return

    lines = [
        f"{u} (no login record, files untouched since {t})"
        if not e
        else f"{u} ({e}) last login {t}"
        for u, e, t in newly_flagged
    ]
    message = (
        f"{len(newly_flagged)} account(s) newly flagged for deletion "
        f"(inactive {STALE_DAYS}+ days, or no login record and files "
        f"untouched {LEGACY_STALE_DAYS}+ days):\n" + "\n".join(lines)
    )
    notify(message)


if __name__ == "__main__":
    main()
