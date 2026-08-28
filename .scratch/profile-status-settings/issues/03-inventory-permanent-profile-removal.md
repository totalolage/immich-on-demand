# Inventory permanent Profile removal

Type: research
Status: resolved
Blocked by:

## Question

Which exact application-owned artifacts must permanent Profile removal erase, and what minimal interruption-safe procedure can erase only the selected Disabled Profile, require an empty Upload queue, perform no Immich request, and make its Profile ID reusable?

## Evidence required

- Inventory selected-Profile config, Secret Service items, state, catalog sidecars, Upload recovery, cache, runtime files, generated thumbnail records, unit enablement, and existing retirement residue.
- Distinguish application-owned data from journals, backups, and Nautilus-owned star records.
- Cover symlink, ownership, mount, lock, race, crash, partial deletion, and concurrent-other-Profile cases.
- Decide whether the operation can be resumable without adding a registry or tombstone that violates the no-trace result.

## Answer

Use one config-last, descriptor-relative, known-shape purge under the existing
global, Profile, and mount locks. Require disabled/stopped units and a truly
empty, non-quarantined `UploadQueue`; delete exact Profile Secret Service items,
narrow URI/hash-matched thumbnail records, the selected XDG roots and exact
mount leaf lock; retain user mount directories, backups, journals, Nautilus
stars, and shared coordination files. Every pre-commit deletion is idempotent;
after the config commit, only an already-safe empty scaffold can remain, so no
registry or tombstone is required and the ID is reusable.

Research: [Permanent Profile removal](../../../docs/research/permanent-profile-removal.md)
