#!/bin/bash
# Make sure cron is running
randpass MND | grep pass: | cut -f2 -d: | sed 's/\s//g' > /usr/enable_mkuser
echo "STARTUP CODE:$(cat /usr/enable_mkuser)"

/etc/init.d/cron start >/dev/null 2>&1
# `cron <file>` is wrong -- the daemon binary takes no positional file
# argument at all (confirmed: `cron --help`/`-h` both just error with
# "usage: cron") and silently ignores it, leaving root's crontab empty.
# `crontab <file>` is the actual command that installs a schedule for the
# already-running daemon to pick up.
crontab /root/crontab.txt
cd /

python3 /usr/local/bin/make_users.py

# make_users.py's useradd calls already give recreated accounts a locked
# shadow entry, and any account baked into the image at build time already
# has one too -- so shadow needs no restoring here. (This used to instead
# do `cp /home/shadow /etc/shadow`, blindly overwriting the live shadow
# file with a frozen snapshot from the persisted /home volume. Since that
# snapshot predates any account created since it was last frozen -- e.g.
# the `notify` service user -- every boot silently deleted those accounts'
# shadow entries, breaking anything that needs to authenticate/su as them.
# No real password hashes were ever in that snapshot -- every entry in it
# was already locked (`!`/`*`) -- so nothing of value was being preserved.)
# pwconv is kept as a cheap, idempotent safety net: it adds a locked entry
# for any /etc/passwd account that's somehow still missing one, and is a
# no-op otherwise.
pwconv

# home_fs already has real content by now, so useradd -m in cilogon.docker
# won't have populated this on its own -- ensure it every boot instead.
mkdir -p /home/notify
chown notify:notify /home/notify

jupyterhub --ip 0.0.0.0 --port 443 -f jup-config.py 2>&1 | tee /var/log/jup-log.txt
