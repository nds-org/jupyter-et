#!/usr/bin/env python3
# Copyright (c) 2019 Steven R. Brandt, and Roland Haas
#
# Distributed under the LGPL
#
# Run periodically (see crontab.txt) to flag accounts that haven't logged in
# for STALE_DAYS. This never deletes anything itself: it only maintains
# pending_deletion.txt and sends a Telegram message reporting its current
# contents every run. Run delete_flagged_users.py separately to actually
# remove them.
#
# Also flags a second, riskier category: home directories that predate
# user_registry.txt entirely (so we have no successful-login history for
# them). We still try to recover an email for these, in order:
#   1. bad-login.txt -- jup-config.py logs the email of every *rejected*
#      CILogon attempt there, keyed by the same normalize_username() value
#      used for the home dir.
#   2. name_map.txt -- username -> the raw OAuth "name" normalize_username
#      was first called with, which is often (but not always -- it can
#      also be an ORCID URL or an opaque numeric CILogon id) the email
#      itself, from whenever this username was first assigned, accepted or
#      not. Only used when it actually looks like an email address.
# Only truly never-seen accounts fall back to an empty email field, for
# which delete_flagged_users.py can't produce a whitelist hash.
#
# pending_deletion.txt is capped at MAX_PENDING: every run, we re-rank *all*
# currently-eligible candidates by staleness (oldest activity first) and
# keep only the most-stale MAX_PENDING overall, replacing the file's
# content each time (not appending) -- so it never grows without bound the
# way an append-forever design would. Every run sends a Telegram message
# listing the current top set -- a standing nightly reminder, not a diff --
# so it's always at most MAX_PENDING lines, whether or not anything changed
# since last night.
import datetime
import os
import re
import shlex
import subprocess

REGISTRY = "/home/user_registry.txt"
EXEMPT = "/home/cleanup_exempt.txt"
PENDING = "/home/pending_deletion.txt"
BAD_LOGIN = "/home/bad-login.txt"
NAME_MAP = "/home/name_map.txt"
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


# jup-config.py writes lines here of the form:
#   'username' who is 'Full Name' from 'IdP' with email 'email@example.com'
# for every rejected (not-whitelisted) CILogon attempt, where `username` is
# the same normalize_username() value a successful login would have used
# for the home dir.
BAD_LOGIN_RE = re.compile(
    r"^'([^']*)' who is '([^']*)' from '([^']*)' with email '([^']*)'$"
)


def read_bad_login_emails():
    emails = {}
    if os.path.exists(BAD_LOGIN):
        with open(BAD_LOGIN, errors="replace") as fd:
            for line in fd:
                m = BAD_LOGIN_RE.match(line.strip())
                if m:
                    username, _full_name, _idp, email = m.groups()
                    if email:
                        emails[username] = email
    return emails


# name_map.txt lines are "username:full", written by normalize_username()
# in jup-config.py -- `full` is whatever raw "name" the OAuth provider
# handed back the first time this username was assigned, which is often
# an email but can just as easily be an ORCID URL (http://orcid.org/...)
# or an opaque numeric CILogon id (user0000000...), so it's only trusted
# here when it actually looks like an email address.
NAME_MAP_LINE_RE = re.compile(r"^(\w+):(.*)$")
EMAIL_RE = re.compile(r"^[^\s@:]+@[^\s@:]+\.[^\s@:]+$")


def read_name_map_emails():
    emails = {}
    if os.path.exists(NAME_MAP):
        with open(NAME_MAP, errors="replace") as fd:
            for line in fd:
                m = NAME_MAP_LINE_RE.match(line.rstrip("\n"))
                if m:
                    username, full = m.groups()
                    if EMAIL_RE.match(full):
                        emails[username] = full
    return emails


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
    bad_login_emails = read_bad_login_emails()
    name_map_emails = read_name_map_emails()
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
            email = bad_login_emails.get(name) or name_map_emails.get(name, "")
            candidates.append((name, email, last_activity.isoformat(), "legacy"))
    return candidates


def find_all_eligible(registry, exempt):
    # Each entry is (username, email, timestamp_iso, kind), where kind is
    # "registry" (a real recorded last login) or "legacy" (no successful
    # login on record -- timestamp is file-mtime-based "last activity", and
    # email, if present, came from a *rejected* login attempt in
    # bad-login.txt, not a successful one). main() uses kind to word the
    # Telegram message accurately; the file format itself doesn't care.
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
            eligible.append((username, email, last_login_iso, "registry"))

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

    eligible = find_all_eligible(registry, exempt)
    # Most-stale (oldest timestamp) first.
    eligible.sort(key=lambda e: e[2])
    top = eligible[:MAX_PENDING]

    with open(PENDING, "w") as fd:
        for username, email, last_login_iso, _kind in top:
            fd.write(f"{username}:{email}:{last_login_iso}\n")
    os.chmod(PENDING, 0o0600)

    if not top:
        print("No accounts currently pending deletion")
        return

    # Report the current top set every run, whether or not it changed since
    # last night -- this is a standing nightly reminder of who's pending,
    # not a diff. It's capped at MAX_PENDING, so it can never grow into a
    # spammy wall of text even after a long gap with nobody running
    # delete_flagged_users.py. Word legacy entries carefully: an email
    # recovered for one came from bad-login.txt (a rejected attempt) or
    # name_map.txt (the raw identifier from whenever this username was
    # first assigned, accepted or not) -- either way we don't actually know
    # whether it was ever a *successful* login, so it must not be described
    # as a "last login".
    def describe(u, e, t, kind):
        if kind == "registry":
            return f"{u} ({e}) last login {t}"
        if e:
            return (
                f"{u} (no successful login on record; {e} on file from a "
                f"past CILogon attempt; files untouched since {t})"
            )
        return f"{u} (no login record, files untouched since {t})"

    lines = [describe(u, e, t, kind) for u, e, t, kind in top]
    message = (
        f"{len(top)} account(s) pending deletion "
        f"(inactive {STALE_DAYS}+ days, or no login record and files "
        f"untouched {LEGACY_STALE_DAYS}+ days):\n" + "\n".join(lines)
    )
    notify(message)


if __name__ == "__main__":
    main()
