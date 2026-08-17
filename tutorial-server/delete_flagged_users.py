#!/usr/bin/env python3
# Copyright (c) 2019 Steven R. Brandt, and Roland Haas
#
# Distributed under the LGPL
#
# Run manually, e.g.:
#   docker exec et-juphub /usr/local/bin/delete_flagged_users.py
# to actually remove an account flag_stale_users.py flagged. Processes
# exactly one entry per invocation -- the most-stale, i.e. the first line
# in pending_deletion.txt, which flag_stale_users.py already writes in
# most-stale-first order -- so run it repeatedly to work through the
# backlog at whatever pace you're comfortable with, rather than deleting
# everything currently pending in one shot. Deletes the Linux user + home
# directory, and strips the user from name_map.txt and user_registry.txt.
# This cannot touch the external tutorials-whitelist.txt (that's
# maintained outside this server), so it prints the whitelist hash for the
# deleted user's email for manual removal there.
#
# --dry-run prints which account would be deleted (and its whitelist hash,
# same as a real run would) without touching anything -- no userdel, no
# rmtree, no edits to pending_deletion.txt/name_map.txt/user_registry.txt.
import argparse
import base64
import hashlib
import os
import pwd
import re
import shutil
import subprocess

PENDING = "/home/pending_deletion.txt"
NAME_MAP = "/home/name_map.txt"
REGISTRY = "/home/user_registry.txt"


def codeme(m):
    m = m.lower()
    if isinstance(m, str):
        m = m.encode()
    h = hashlib.md5(m)
    v = base64.b64encode(h.digest())
    s = re.sub(r'[\+/]', '_', v.decode())
    return s[:-2]


def strip_username(path, username):
    if not os.path.exists(path):
        return
    with open(path) as fd:
        lines = fd.readlines()
    kept = [l for l in lines if not l.startswith(username + ":")]
    with open(path, "w") as fd:
        fd.writelines(kept)
    os.chmod(path, 0o0600)


def delete_account(username):
    home = "/home/" + username
    try:
        pwd.getpwnam(username)
    except KeyError:
        if os.path.isdir(home):
            shutil.rmtree(home)
        return
    subprocess.run(["userdel", "-r", username], check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which account would be deleted without deleting it",
    )
    args = parser.parse_args()

    if not os.path.exists(PENDING):
        print("Nothing pending")
        return

    with open(PENDING) as fd:
        lines = [l.strip() for l in fd if l.strip()]

    if not lines:
        print("Nothing pending")
        return

    line, rest = lines[0], lines[1:]
    parts = line.split(":", 2)
    if len(parts) != 3:
        print(f"Skipping malformed line, leaving it in place: {line}")
        return
    username, email, last_login_iso = parts

    if args.dry_run:
        print(
            f"Would delete {username} ({email or 'no email on file'}), "
            f"last activity {last_login_iso}"
        )
        print(f"{len(rest)} other account(s) would remain pending")
    else:
        try:
            delete_account(username)
            strip_username(NAME_MAP, username)
            strip_username(REGISTRY, username)
            print(f"Deleted {username} ({email or 'no email on file'})")
        except Exception as e:
            print(f"FAILED to delete {username}: {e}")
            return

        with open(PENDING, "w") as fd:
            for remaining_line in rest:
                fd.write(remaining_line + "\n")
        os.chmod(PENDING, 0o0600)
        print(f"{len(rest)} account(s) still pending")

    if email:
        print(
            f"\n{'Would remove' if args.dry_run else 'Remove'} this hash "
            f"from tutorials-whitelist.txt: {codeme(email)}  # {username} "
            f"<{email}>"
        )
    else:
        print(
            "\n(no email on file, can't compute a whitelist hash -- check "
            "tutorials-whitelist.txt manually if needed)"
        )


if __name__ == "__main__":
    main()
