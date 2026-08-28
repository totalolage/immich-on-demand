# Permanent Profile removal

Status: decision-ready research
Date: 2026-08-28
Examined baseline: working tree at `7fffd9764494ca0317e85a761231acc7c8d1b5f2`

## Decision

Implement one local-only `purge_profile(Profile)` lifecycle operation. It accepts
an exact, already-confirmed Profile ID, requires the Profile's systemd units to
be disabled and stopped, takes the existing global management, Profile service,
and mount locks, proves the complete Upload queue empty, and then erases only
artifacts attributable to that ID. It must not construct an `ImmichClient`, read
an API-key secret, use the control socket, or make any HTTP request.

The operation is retryable rather than transactional. It validates the entire
target first, performs only idempotent deletions, and removes the authoritative
config last. A crash before that last step leaves the Profile discoverable and
safe to retry. A crash during the final config-directory removal can leave only
an empty config scaffold; the existing creation rules may reuse that scaffold
because every other selected-Profile artifact has already been verified absent.
This gives interruption safety without a registry, tombstone, or retained
retirement record.

Do not reuse `retire_profile()`. Retirement deliberately renames
`config.json` to `config.retired.json` and preserves credentials and all four
persistent roots. Permanent removal has a different postcondition: the ID is
immediately reusable and neither config name remains. See
[`profiles.retire_profile`](../../src/immich_on_demand/profiles.py) and its
preservation tests in [`test_profiles.py`](../../tests/test_profiles.py).

## Exact artifact inventory

`select_profile(ID)` is the only path authority. It validates the ID and derives
the following selected roots; removal must never derive a target from URL,
owner UUID, asset UUID, mount basename, or a filesystem scan:

| Artifact | Exact selected scope | Removal rule |
| --- | --- | --- |
| Configuration | `$XDG_CONFIG_HOME/immich-on-demand/profiles/ID/` | Delete the app-written `config.json`, an existing `config.retired.json`, and interrupted `.config.json.<hex>` save temporaries. Refuse unknown entries, including user backups. Remove this directory last. |
| Catalog state | `$XDG_STATE_HOME/immich-on-demand/profiles/ID/` | Delete the owned `catalog.db` and SQLite `-wal`, `-shm`, or `-journal` sidecars, then the selected state directory. |
| Upload recovery | `$XDG_DATA_HOME/immich-on-demand/profiles/ID/uploads/` | Open with `UploadQueue` while the service lock is held. Startup recovery may finish committed/cancelled cleanup or turn an interrupted write into Blocked. Require `list() == ()`, `quarantined_count == 0`, and an empty queue directory before removing it and the selected data directory. Any valid, Blocked, malformed, quarantined, or cleanup entry prevents removal. |
| Hydrated originals | `$XDG_CACHE_HOME/immich-on-demand/profiles/ID/originals/` | Remove only owned regular UUID cache files and app-format `.<UUID>.<suffix>` download temporaries, then the selected cache directory. Refuse unknown entries rather than treating a user backup as app-owned. |
| Runtime | `$XDG_RUNTIME_DIR/immich-on-demand/profiles/ID/` | Remove a provably stale owned `control.sock`, unlink the held owned `service.lock`, and remove the selected runtime directory. The shared `profiles.lock` and shared registry directories remain. |
| Credentials | Secret Service items with exact attributes `application=immich-on-demand`, `profile=ID`, `server=<canonical origin>`, and `purpose=read-only|mutation` | Search by application and Profile, filter to the exact recognized four-attribute schema, delete every match including duplicates and stale server origins, then search again and require zero. Do not delete legacy items lacking `profile` or items with extra attributes. |
| Generated Preview records | `$XDG_CACHE_HOME/thumbnails/{normal,large,x-large,xx-large}` and `fail/gnome-thumbnail-factory` | Delete only owned regular PNGs whose `Thumb::URI` is beneath the selected canonical mount URI **and** whose filename equals `md5(Thumb::URI).hexdigest() + ".png"`. Scan the fixed shared directories so stale aliases no longer present in the catalog are included. Never sweep the shared thumbnail cache. |
| Unit state | `immich-on-demand@ID.service`; additionally `immich-on-demand.service` for `default` during the compatibility release | Removal is available only when all relevant units are disabled and stopped. Reassert disablement and clear a loaded unit's failed state before config commit. The packaged template is shared and remains installed. |
| Exact mount lock | `$XDG_RUNTIME_DIR/immich-on-demand/mounts/<sha256(resolved-mount)>` | After acquiring the existing hierarchical mount-lock set, unlink only the selected exact-mount leaf lock while its descriptor is held. Ancestor lock files and `profiles.lock` are shared coordination objects, not selected-Profile artifacts. |

The XDG locations match the current [`Profile` layout](../../src/immich_on_demand/profiles.py).
The XDG specification distinguishes configuration, persistent state/data,
non-essential cache, and session runtime data, and explicitly places sockets in
`XDG_RUNTIME_DIR`: [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/).

The global thumbnail cache is a deliberate shared namespace. The FreeDesktop
standard keys each record by the MD5 of its canonical URI and stores `Thumb::URI`
inside the PNG; those two facts permit a narrow selected-mount cleanup without a
catalog or ownership registry: [Thumbnail Managing Standard](https://specifications.freedesktop.org/thumbnail/latest-single/).
Current code creates `large` successes and GNOME failure records, but inspecting
all four standard success directories also removes older or competing records
that the service previously reconciled for the same virtual URI. See
[`thumbnails.py`](../../src/immich_on_demand/thumbnails.py).

## Artifacts deliberately retained

- The configured mount directory. It is a user-selected external path, may have
  existed before configuration, and the application records no proof that it
  created it. Disabled mounts are already empty.
- systemd journal entries, coredumps, shell history, package files, and installed
  unit/desktop/extension files. They are system or shared records, not one
  Profile's application-owned storage.
- User backups, including an unexpected backup placed inside a Profile root.
  Unknown entries make removal stop for inspection; they are never recursively
  guessed to be application-owned.
- Nautilus/TinySPARQL star records. Nautilus owns that database, and the agreed
  removal boundary explicitly excludes it.
- Shared application directories and coordination files: each XDG
  `immich-on-demand/profiles/` registry, the global `profiles.lock`, and mount
  ancestor locks still usable by other Profiles.

`systemctl disable` removes unit enablement symlinks but does not stop a running
unit unless combined with `--now`; `reset-failed` clears the manager's recorded
failure state. Removal therefore checks both persistent enablement and runtime
state instead of treating either as the other:
[systemctl manual](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html).

## Minimal removal sequence

1. Validate the literal confirmation against `Profile.id`. Resolve all paths
   with `select_profile(ID)`. Require exactly one strict authoritative config:
   active `config.json`, or legacy retirement residue `config.retired.json`.
   Strictly parse it to capture the displayed URL and resolved mount path.
2. Through the user systemd manager, require the relevant unit names disabled
   and stopped. For `default`, include both the template instance and the
   compatibility singleton. Do not continue from activating, deactivating,
   draining, or failed-running state.
3. Acquire the existing locks in their existing order: exclusive global
   `profiles.lock`, exclusive selected `service.lock`, then the hierarchical
   mount locks. Revalidate config identity and unit state after locking. Refuse
   a mounted mount path or any overlap with another configured Profile. This
   also makes purging old retirement residue safe when its former path may have
   been reused.
4. Preflight every selected root through directory descriptors. Require the
   application/registry/selected directories to be real user-owned mode-0700
   directories and config/lock files to retain their strict type, owner, mode,
   and link-count rules. Enumerate only the known shapes above. Refuse symlinked
   roots, nested mounts, wrong owners, hard-linked strict files, and unknown
   entries before deleting anything.
5. If the Upload root exists, open `UploadQueue` and keep its directory lock
   through the emptiness check and directory removal. Empty means no returned
   jobs, no quarantined names, and no directory entries—not merely
   `pending_uploads == 0` from the running service's owner-filtered status.
6. Remove and verify selected-mount thumbnail records. Delete every exact
   selected-Profile Secret Service item and verify the exact search is empty.
   Secret Service deletion can return a prompt; a dismissed prompt aborts the
   purge and keeps config for retry. The protocol defines the delete prompt and
   completion contract: [Secret Service Item.Delete](https://specifications.freedesktop.org/secret-service/latest/org.freedesktop.Secret.Item.html)
   and [prompt semantics](https://specifications.freedesktop.org/secret-service/latest/prompts.html).
7. Delete the known state, empty data, cache, and runtime contents with
   descriptor-relative operations; fsync each changed directory. Do not follow
   symlinks. Directory-relative APIs avoid changed-prefix races, while
   `openat2(RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV)` can refuse nested symlinks
   and bind mounts on the Linux Reference system:
   [`open(2)` rationale](https://man7.org/linux/man-pages/man2/open.2.html),
   [`openat2(2)` resolution rules](https://man7.org/linux/man-pages/man2/openat2.2.html),
   and [`symlink(7)` unlink behavior](https://man7.org/linux/man-pages/man7/symlink.7.html).
8. Unlink the exact-mount leaf lock while held. Reassert systemd disablement,
   require the units stopped, and reset any loaded failed state. Requery Secret
   Service and verify the state/data/cache/runtime selected roots are absent.
9. In the config directory, remove known save temporaries first and fsync. Then
   unlink the sole authoritative config, fsync, remove the now-empty selected
   config directory, and fsync its `profiles/` parent. There is no fallible
   selected-Profile cleanup after this commit point. Release the held lock
   descriptors; their shared parents remain.

The Secret Service API's `Delete` method completes deletion directly or returns
a prompt object; it does not make deletion transactional with filesystem state.
That is why config-last retryability is the smallest honest guarantee. The
installed SecretStorage 3.5 implementation waits for that prompt and reports a
dismissal rather than silently continuing: [SecretStorage documentation](https://secretstorage.readthedocs.io/en/latest/).

## Interruption and concurrency contract

- Before authoritative config removal, any crash leaves a visible Profile or
  explicit retirement residue. Re-running the same confirmed operation skips
  absent targets, re-verifies Secret Service, and continues.
- After authoritative config removal begins, all non-config targets have been
  durably removed and verified. A crash can leave only an empty selected config
  scaffold; that scaffold is already the existing safe creation-resume state.
- Holding `profiles.lock` excludes app creation, settings save, retirement, and
  migration. Holding `service.lock` proves no filesystem/drain service owns the
  Profile. Holding mount locks excludes a service using the same or nested mount.
- Other running Profiles keep their service locks and roots. Root deletion uses
  only the selected paths. Thumbnail cleanup uses the selected mount URI and is
  refused if another configured Profile overlaps it. Secret deletion uses the
  exact selected ID, even when two Profiles share server and user identities.
- Same-user processes that bypass every application lock are outside the
  cooperative lifecycle boundary. Identity is nevertheless rechecked before
  unlink, so a changed target fails closed instead of widening deletion.

## Acceptance checks

1. Seed two Profiles with identical server/user/asset IDs and similarly named
   files. Purge A while B runs; byte-hash B's four roots and Secret items before
   and after, and record zero HTTP calls.
2. Exercise active config and `config.retired.json` residue. After success,
   `profiles()` omits the ID, `has_profile_api_keys(ID)` is false, every selected
   root is absent, the exact leaf mount lock is absent, and `manage_profile()`
   can create the same ID.
3. Put one job in every Upload state plus malformed and quarantined entries.
   Every case blocks removal until the queue is truly empty; no payload byte is
   deleted by the failed attempt.
4. Inject failure or process death after each thumbnail, Secret item, root,
   config temporary, config unlink, directory fsync, and rmdir step. Retrying
   reaches the same no-trace result and never adopts old state into a new ID.
5. Replace each selected root or known child in turn with a symlink, hard link,
   foreign-owned entry, nested mount, or raced inode. Removal refuses it and
   leaves the external target unchanged.
6. Seed selected-mount thumbnail records in every standard directory, unrelated
   records, malformed PNGs, and Nautilus star records. Remove only exact
   URI/hash matches; unrelated thumbnails and every star record remain.
7. Keep the configured mount directory and a user backup untouched. Keep
   journal history and installed shared package files untouched.

## Consequence for implementation

This needs one concrete lifecycle function plus narrow helpers in the existing
`profiles`, `settings`, and `thumbnails` modules. It does not need a purge
registry, deletion daemon, generic recursive-removal utility, Profile tombstone,
remote API client, or new dependency. The deliberately known-shape deletion is
shorter and safer than a generic recursive tree remover because it stops when
the inventory is wrong.
