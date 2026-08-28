# Design background Upload draining

Type: research
Status: resolved
Blocked by:

## Question

What is the smallest crash-safe way for Disable to remove the mount and reject new writes while the existing Profile service continues Pending uploads independently of the settings application, exits after the queue empties, and reports a blocked drain as Needs attention?

## Evidence required

- Trace the current FUSE, service, Upload queue, control, and systemd stop/restart ownership end to end.
- Define the durable desired state before the controller can disappear.
- Cover normal completion, controller exit, service crash/restart, offline Immich, retryable failure, ambiguous remote publication, and safe Abort.
- Reuse the existing Profile service and queue; do not introduce a process per Upload or silently discard local bytes.
- Identify the minimum status and notification seam needed by the controller.

## Answer

Use the existing systemd-supervised Profile process with a durable Profile-local `enabled -> draining -> disabled` lifecycle. `disable` fsyncs `draining` before closing FUSE mutation admission; the controller disables the unit without `--now`, while the service unmounts and keeps only its queue/reconnect/control scope alive. It writes `disabled` and exits 0 only when every queue entry and quarantine record is gone; blocked or ambiguous work remains local, becomes Needs attention, and permits only the queue's existing safe Cancel predicate. The controller needs three new status fields (`lifecycle`, `mounted`, `upload_attention`) and sends a replayable stable-ID GNotification. Full contract and failure matrix: [Background Upload draining](../../../docs/research/background-upload-draining.md).
