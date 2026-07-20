# Contract fixtures

`valid/` contains at least one representative envelope for every public schema. `invalid/`
contains one deliberate boundary violation for every schema.

The files are review inputs as well as tests. Keep each invalid fixture focused on one rule so a
failure explains the contract being protected. Cross-document integrity is tested separately
because JSON Schema validates one envelope at a time.
