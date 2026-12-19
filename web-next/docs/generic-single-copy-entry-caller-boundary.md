# Generic Single-Copy Entry — Caller Boundary Condition

Status: `PASS_WITH_CALLER_BOUNDARY_CONDITION`
Independent review receipt (2e7 r2): `065bb1dd0e55d9ca1e103ceea199d76d373895f926d460d02c7f7d6b50be89c4`

## Required boundary

This tool is a **controlled local scheduler-only** single-copy transaction
entry. Trusted authority comes from the controlled scheduler itself generating
receipts and independently storing/referencing trusted raw SHA-256 pins outside
the target output directory after the operation.

- It is **not** a web/user interface and must not be exposed as one.
- Accepting an arbitrary caller-supplied receipt file and SHA-256 pin does not
  constitute authentication. The caller boundary must enforce that only the
  controlled local scheduler can supply those arguments and that the trusted
  receipt/pin is held outside the writable target directory.
- A single party able to write the target output directory cannot change the
  external trusted raw pin held by the controlled scheduler.
- `reverify` (including `--finalize`) is pure read and stdout-only; it writes no
  files, does not copy, and does not modify the source.
- `rollback` and `reverify --finalize` require scheduler-held trusted receipt
  raw SHA-256 plus local object identity (`os.stat.st_dev`/`st_ino`); the tool
  rejects receipts taken from inside the target directory, shared hardlinks,
  replaced same-path file identities, mismatched raw pins, and forged bindings.

## Public tool and test paths

- Tool: `web-next/tools/generic_single_copy_entry.py`
- Standard tests: `web-next/tools/test_generic_single_copy_entry.py`
- Test command (portable, synthetic temp fixtures only):
  `python -I -X utf8 -m unittest discover -s web-next/tools -p "test_generic_single_copy_entry.py" -v`

## Public/private separation

Public: this tool, its standard tests, and this boundary note. They contain no
local absolute paths and no real row keys/fids.

Private and intentionally excluded from the public tree: the local 16-year
actual-execution manifest, local year bundles, local validation/rebase tooling,
and all real file paths / row keys. Actual copies remain governed by per-year
evidence and the real heavy-window/independent-verification process, not a
batch run.
