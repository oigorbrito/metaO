# ADR: Python is the only metaO implementation

Date: 2027-01-01
Status: Accepted
Supersedes: `docs/ADR-2026-08-27-CHASSIS-SELECTION-RUST-A.md`, `docs/ADR-2026-08-27-RUST-A-FINAL-SELECTION.md`

## Decision

Remove `experiments/rust-chassis-a` and cancel the staged migration to Rust. The last commit that contains it is `467647562d0a796476321470b395b4ff8751e775`.

## Why

- No `metao` command, script or web console path used the Rust code. `metao.cutover` marked capabilities as `RUST_ACTIVE`, but nothing read that state.
- It was about 31,800 lines to maintain next to the product.
- The selection compared Rust with C#, not with the Python in use. `metao list` takes about 0.1 s in Python, while the agents it calls usually take seconds or minutes.

## What is lost

- The checks that compared Python and Rust decisions. They passed when the code was removed.
- Capabilities that existed only in Rust, marked as removed in `docs/CAPABILITY-MAP.md`: project discovery, governed-execution composition and the formal TLA+ model. None was reachable by an operator.
- External-effect deduplication and owner fencing have separate Python implementations in the project supervisor (#753, #754).

## When to reconsider

A measured need that Python cannot meet. Start from that commit, not from scratch.
