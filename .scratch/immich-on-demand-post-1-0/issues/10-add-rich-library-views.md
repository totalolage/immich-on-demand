# Add All, Album, and People Views

Type: feature
Status: implemented
Target: 1.3
Blocked by: target read-only acceptance

## Scope

Implement the namespace decision with `All`, Albums, and People. Preserve one asset identity across every View and project Immich favorite state through Nautilus Starred.

## Implementation

The root exposes `All`, `Albums`, and `People`. Each asset keeps one inode across every alias, and its link count equals its visible aliases. Only `All` accepts create or unlink. File-manager timestamp sorting replaces the removed date hierarchy. A native Starred toggle updates Immich and then reconciles every alias URI.

The service fetches complete Album and People inventories as a pair and publishes neither until both validate. Incremental asset refresh never infers a relation removal. Preview preparation covers every alias and fetches at most one server Preview per asset.

## Target acceptance

- Each View matches a server-side inventory on the Reference system.
- Assets with several albums or people appear in each relevant directory as hardlinks.
- Native Starred reflects Immich favorite metadata through every alias and never implies Pin.
- Listing every View performs no Hydration.

## Reference result

The format-1 read-only namespace scan passed on August 26, 2026. Before the date and Favorites Views were removed, it found 22,575 aliases for 11,238 file inodes; every reported link count matched the observed aliases, the complete traversal took 0.741 seconds, and the original cache stayed at 243 files. On August 27, a native-star prototype observed an Album toggle, transactionally added its All alias, and Nautilus updated without restart. The format-3 three-View migration and server inventories remain pending on the Reference system.
