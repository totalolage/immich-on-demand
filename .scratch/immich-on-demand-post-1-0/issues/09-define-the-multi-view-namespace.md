# Define the multi-View namespace

Type: decision
Status: resolved
Target: 1.3
Blocked by: none

## Scope

Replace the Flat library root with stable top-level Views `All`, `Albums`, and `People`. Reuse one inode for an asset across Views so repeated entries behave as hardlinks and share Hydration, Pin, Favorite, Preview, and mutation state.

## Acceptance

- The namespace defines escaping, collisions, empty values, deleted collections, renamed collections, and assets with many memberships.
- One asset shown in several Views reports one inode and one link count that matches visible entries.
- A refresh never renames an existing asset entry because a later collision arrives.
- The migration from the Flat library preserves local cache and catalog identity.

## Answer

The Library root contains `All`, `Albums`, and `People`. The All View contains one View alias for every visible asset. It is the only View that accepts create or unlink. The other Views are read-only. Timestamp sorting replaces the redundant date hierarchy, and Nautilus Starred replaces a separate Favorites View.

Every View alias uses the asset's existing Library name and inode. The catalog stores each active directory-to-asset membership once and calculates `st_nlink` from the active aliases. Repeated album membership or face matches collapse to one alias. Listing and lookup use only this materialized local projection.

Collection directories use the stable album or person ID as identity. The first observed safe label becomes the mounted name. Empty labels use `Unnamed` plus the full stable ID. A sibling collision appends the full stable ID without renaming an existing directory. A later server rename is observed during reconciliation but does not change the persisted mounted name. A deleted collection becomes inactive but keeps its inode and name reservation. The same ID can therefore return at the same path. Empty server Albums remain visible.

The catalog exposes `node`, `lookup`, `children`, and `aliases`. FUSE, URI controls, and Preview handling use this interface and do not know View rules. Remote adapters validate complete Album and People facts before the catalog replaces their projection. The catalog remains the only writer and publishes each projection in one SQLite transaction.

Migration keeps every asset row, inode, Library name, Pin, trust record, and asset-ID cache key. Namespace format 3 transactionally removes the old `by Date` and `Favorites` directories and aliases, then rebuilds the three Views. URI-keyed Preview records are reconciled without Hydration. A failed migration leaves the previous transaction intact and prevents the mount.
