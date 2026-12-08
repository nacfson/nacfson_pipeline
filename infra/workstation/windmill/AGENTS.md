# Local Windmill ops stack — agent notes

Scope: `infra/workstation/windmill/`. Full contract and security model: [README.md](README.md).

## Start and stop

```bash
./infra/workstation/windmill/windmill.sh        # start (defaults: TTL 60 min, port 8000)
./infra/workstation/windmill/windmill.sh down   # stop early; otherwise the TTL timer stops it
```

No flags. Configuration comes from environment variables whose defaults are declared at the top of `windmill.sh`; names and meanings are in README section 1.

## Logging in

There is no registration and no fixed password. Every start seeds `admin@windmill.dev` with a fresh random password and writes it to the per-session state file:

```bash
grep -F WINDMILL_ADMIN_PASSWORD "${XDG_RUNTIME_DIR:-/tmp}/nacfson-windmill-$(id -u)/runtime.env"
```

Sign in at http://127.0.0.1:8000 with `admin@windmill.dev` and the value after `=`, workspace `ops`. The password is regenerated on every start, so read it again after each start. Never commit it, and never copy it into tickets, logs, or chat.

## Facts worth knowing

- The UI binds to loopback only.
- The state directory (mode 0700) holds `runtime.env` with the DB, superadmin, and admin passwords; teardown deletes it.
- Docker must be reachable as the invoking user; on debian-0 the rootless daemon is selected with the `rootless` Docker context.
