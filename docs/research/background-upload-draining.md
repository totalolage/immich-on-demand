# Background Upload draining

Status: design recommendation
Date: 2026-08-28
Examined baseline: Immich On-Demand development tree, pyfuse3 3.5, systemd user services, GLib/GIO notifications

## Decision

Disable must put the existing Profile service into a durable drain mode. It must not fork, daemonize, disown a child, or create one process per Upload. The same systemd-supervised process that owns the Profile's `UploadQueue` must stop accepting filesystem mutations, unmount FUSE, continue the existing upload worker and control socket, and exit cleanly only after the queue is provably empty.

Persist one strict Profile-local lifecycle record under `profile.state`, with exactly these values:

| Lifecycle | Contract |
| --- | --- |
| `enabled` | A service start may mount the Profile. |
| `draining` | A service start must never mount; it resumes Pending uploads and remains available for Retry and safe Abort. |
| `disabled` | A service start must never mount and exits without opening remote sessions when the queue is empty. |

Use an owned mode-`0600` regular file with no links or symlink traversal. Replace it atomically from a same-directory temporary, `fsync` the file, rename it, then `fsync` the Profile state directory. Missing state means `enabled` only for migration of an existing Profile; every newly created Profile gets an explicit record. This file is the crash authority. Unit enablement is reconciled to it, not used as the drain transaction log.

## Why the current process can own the drain

The current template already runs exactly one foreground process per Profile and asks systemd to restart it on failure ([unit](../../packaging/immich-on-demand@.service#L4-L10)). The queue itself takes an exclusive lock, recovers interrupted manifest updates, turns an interrupted `writing` job into durable `blocked/interrupted-write`, and finishes interrupted committed/cancelled cleanup ([queue startup](../../src/immich_on_demand/uploads.py#L270-L315), [recovery](../../src/immich_on_demand/uploads.py#L1381-L1440)). Its payload and manifest updates are already fsync-backed. The upload worker is already a single independent loop over due queue jobs ([worker](../../src/immich_on_demand/service.py#L953-L991)). Nothing useful is gained by another daemon.

What prevents draining today is task ownership: when `pyfuse3.main()` returns, the service calls `pyfuse3.close(unmount=True)` and immediately cancels the nursery that also contains the upload worker and control server ([service shutdown](../../src/immich_on_demand/service.py#L1790-L1875)). pyfuse3 explicitly defines `terminate()` as a graceful end to the FUSE main loop and `close(unmount=True)` as the operation that ensures the filesystem is unmounted. [[pyfuse3 FUSE API](https://pyfuse3.readthedocs.io/en/stable/fuse_api.html)] The smallest refactor is therefore to give mount-only tasks their own cancellation scope while the queue worker, reconnect logic, and control server remain in the service scope.

## Exact Disable handshake

1. The controller sends one new bounded control request, `disable`. The service atomically writes `draining` and fsyncs it **before replying**. If that write fails, Disable fails and the mount remains enabled.
2. After the durable write, the filesystem closes a mutation-admission gate. New `create`, `write`, size-changing `setattr`, replacement `rename`, trash, Favorite, and other mutation entry points fail read-only. It lets already-running local callbacks reach a safe local boundary; it does not wait for remote upload completion.
3. Any open `writing` Upload that cannot be proven complete is retained and changed to `blocked/interrupted-write`; it is never sealed and uploaded speculatively. The existing queue already treats an interrupted write this way after a crash, while `release()` normally seals only the final handle and wakes the worker ([release](../../src/immich_on_demand/filesystem.py#L423-L515), [startup recovery](../../src/immich_on_demand/uploads.py#L1395-L1437)). The normal drain path must perform the same conservative transition before closing those descriptors.
4. The mount-only scope calls `pyfuse3.terminate()`, waits for the main loop, and calls `pyfuse3.close(unmount=True)`. Only after the mount is gone does the service report `mounted: false`. The upload worker, remote-reconnect loop, queue, catalog, and control socket remain alive.
5. After the service acknowledges the durable transition, the controller runs the equivalent of `systemctl --user disable immich-on-demand@ID.service` **without** `--now`. systemd documents that `disable` removes enablement symlinks but does not stop a running unit; `--now` is the option that adds a stop. [[systemctl](https://man.archlinux.org/man/systemctl.1.en)] This is the platform seam that allows the already-supervised process to drain.
6. The controller may now disappear. On its next activation it reconciles lifecycle and systemd: `enabled` must be enabled; `draining` must be disabled but started if inactive; `disabled` must be disabled and left inactive. Thus a logout or a manual stop pauses a drain without losing it, and the next graphical-session controller resumes it.

The ordering makes every interruption conservative. A controller crash before step 1 changes nothing. A crash after the `draining` fsync can leave an enablement symlink behind, but a restarted service reads `draining` before any mount preparation and cannot remount. A controller crash after `systemctl disable` leaves the active service running. Enable uses the inverse safe ordering: persist `enabled` first, then `enable --now`; a crash between them delays the mount but cannot create the wrong one.

systemd's `[Install]` section is not interpreted as runtime service logic, and an active unit remains runtime-managed after its enablement symlink is removed. [[systemd.unit](https://man.archlinux.org/man/systemd.unit.5.en)] With the existing `Restart=on-failure`, an unclean process exit is restarted, while exit status 0 and an explicit systemd stop are not. [[systemd.service](https://man.archlinux.org/man/systemd.service.5.html#Restart=)] A restarted Profile reads `draining` before mount setup and resumes the same durable queue. If repeated crashes hit systemd's start limit, the lifecycle remains `draining` and the controller shows Failed/Retry; it must not claim Disabled or permit removal.

## Drain-only service scope

On transition from a mounted service, retain the already-open catalog, queue, validated clients, and upload worker. Cancel only mount-specific work: FUSE, Nautilus star synchronization, preview population, pin hydration, restore work, and periodic library refresh.

On a process restart in `draining`, open and validate only the Profile config, credentials, catalog, cache state needed by replacement Pin transfer, and `UploadQueue`; validate remote access; start control, reconnect, and upload work; and do not prepare the mountpoint, populate previews, or initialize pyfuse3. Successful Upload publication must still commit the catalog before queue cleanup, but the drain callback skips FUSE invalidation and thumbnail repaint. A later enabled mount performs its normal refresh and preview work.

The drain worker considers every valid entry in this Profile's queue, not only entries matching the current origin and owner. A mismatched entry is a blocker, because ignoring it would allow Profile removal to erase unexplained local bytes. Completion requires both `queue.list() == ()` and `quarantined_count == 0`. It then fsyncs lifecycle `disabled` and exits 0. A crash after queue cleanup but before that write simply restarts in `draining`, observes the empty queue, writes `disabled`, and exits. A crash after the write restarts, observes `disabled`, and exits without mounting.

## Completion, retry, and Needs attention

| Condition | Drain behavior |
| --- | --- |
| Online, due `pending`/`attempting`/`replacing` | Continue the existing single worker until catalog publication and durable queue cleanup. |
| Immich offline or typed retryable failure | Keep bytes and retry with the existing bounded backoff; report `online: false` or the retryable error. This remains Finishing uploads/Offline, not terminal attention. |
| Lost or structurally ambiguous response | Retain the job, pause automatic drain retry with `ambiguous-response`, and report Needs attention. Manual Retry re-enters the existing checksum/marker reconciliation; Abort remains forbidden once remote publication is possible. |
| `blocked` job, missing mutation access, Profile mismatch, invalid payload, or queue quarantine | Keep the service and control socket alive, report Needs attention, and do not write `disabled`. |
| Safe Abort | Reuse `UploadQueue.cancel` exactly. It accepts only the confirmed current revision/name in `pending` or `blocked`, with no candidate and no possibly successful attempt except a proved server rejection ([cancel predicate](../../src/immich_on_demand/uploads.py#L854-L890)). It makes no Immich request. |
| Queue and quarantine both empty | Write `disabled`, close cleanly, and permit permanent Profile removal. |

The existing queue's remote-ambiguity rule remains the safety basis: a candidate UUID is persisted before verification, retry reconstructs `attempting` or `replacing`, and an Upload that may already exist remotely cannot be cancelled ([candidate and retry](../../src/immich_on_demand/uploads.py#L696-L810)). The checksum plus job marker design bounds retries without treating an unknown response as failure; its Immich and HTTP evidence is recorded in [Queued upload recovery](queued-upload-recovery.md). Drain mode changes only the policy from automatic ambiguous retry to explicit attention and Retry, as requested; it never discards the payload.

## Minimum controller seam

Keep the existing one-request Unix control protocol. Extend `status` with only:

- `lifecycle`: `enabled`, `draining`, or `disabled`;
- `mounted`: a boolean set false only after `pyfuse3.close(unmount=True)` completes;
- `upload_attention`: the number of blocked, ambiguous, mismatched, inaccessible, or otherwise non-progressing jobs.

The existing `pending_uploads`, `upload_quarantined`, `online`, `mutation_enabled`, paged `uploads`, `retry-upload`, and `cancel-upload` responses already provide the remaining count and dialog detail ([status and upload controls](../../src/immich_on_demand/service.py#L1428-L1550), [bounded protocol](../../src/immich_on_demand/control.py#L15-L28)). No subscription protocol or second registry is needed: systemd D-Bus state changes trigger an immediate refresh, and a small bounded status poll while a service is active detects queue transitions.

When `upload_attention` changes from zero to nonzero during `draining`, the settings application sends one `GNotification` with a stable ID derived from the Profile ID and an action that opens that Profile's Pending uploads. GIO states that a stable notification ID replaces the previous notification, notifications can outlive the application, and actions D-Bus-activate the application. [[Gio.Application.send_notification](https://docs.gtk.org/gio/method.Application.send_notification.html)] Withdraw it when attention clears. The durable lifecycle and queue state—not notification delivery—remain authoritative, because GIO also explicitly does not guarantee immediate display. If the user chose Quit, the service continues independently and the controller replays the still-relevant notification on its next activation; the service does not import GTK or restart the controller.

## Acceptance boundary

One integration check should inject a crash after each of: writing `draining`, closing mutation admission, blocking an open writer, unmount completion, disabling the unit, remote response, catalog publication, queue cleanup, and writing `disabled`. Every restart must produce either an unmounted draining service with all local bytes retained, or an inactive disabled Profile with an empty safe queue. Also exercise offline recovery, a retryable 5xx, lost success response, candidate mismatch, missing mutation key, quarantined queue entry, safe Abort, an explicit controller Quit, an explicit systemd stop, and a systemd start-limit failure. No case may remount while lifecycle is `draining` or `disabled`, mark Disabled with local queue bytes, or permit permanent removal before both queue and quarantine are empty.
