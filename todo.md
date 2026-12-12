# TODO

[x] allow user to add paths to cleanup temporary dirs/files  (Settings > CLEANUP.extra_paths, with preview)
[x] move to flask web ui  (`python main.py web`)
[ ] integrate face capture and recognition for student recognition
[x] choose declarative, Windows-first PLEM direction; initial core and profile draft live under `labmanager/plem/` and `plem/`
[x] add the local PLEM profile manager and preview/apply flow to the web UI; record local PLEM events
[ ] finish PLEM hardening (trusted package sources and hashes), installed-state diffs, rollback/recovery, and staged rollout before fleet use
[ ] signed releases + verified self-update (PKG-007)
[ ] per-agent credentials instead of one shared secret key (SEC-003, option B)
