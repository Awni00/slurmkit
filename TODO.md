# TODO

- Notification routes: a command to add or remove a route (today you edit `[[notify.routes]]` in `config.toml`).
- `resubmit` with no selector: exit with code 2, like other usage errors (today it exits 1).
- `resubmit --changed`: drop the "to rerun them: slurmkit resubmit NAME --changed" hint it prints about itself.
- Docs: rerun the width-sweep examples in tracking.md and notifications.md on a cluster; they still show local job ids.
