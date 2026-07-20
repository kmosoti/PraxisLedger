# Schema versioning

## Identity

Every public contract uses JSON Schema 2020-12 and has:

- `$schema`: `https://json-schema.org/draft/2020-12/schema`;
- an absolute `$id` under `https://schemas.praxisledger.dev/v1/`; and
- a payload `schema_version` constant such as `praxisledger.artifact/v1`.

The filename is a discovery convenience. `$id` and `schema_version` are the wire identities.

## Compatibility

A v1 change is backward compatible only when every previously valid v1 document retains the same
meaning and remains valid. Examples may include adding description text or a truly optional field
whose absence preserves semantics.

A change requires a new major contract version when it:

- adds or tightens a required field;
- removes a field or allowed value;
- changes identity, time, confidence, citation, or status semantics;
- changes a field's type or format;
- makes a previously valid document invalid; or
- changes cross-document integrity interpretation.

Storage migrations and public schema versions are related but separate. A database migration does
not require a wire-contract version when logical documents remain compatible.

## Review requirements

Every contract edit requires:

1. a compatibility classification;
2. updated prose specification;
3. at least one valid fixture;
4. at least one invalid boundary fixture;
5. schema self-validation;
6. fixture validation with date-time format checking; and
7. cross-document tests when references or temporal semantics change.

Accepted schema changes that alter architecture require an ADR or a superseding ADR.
