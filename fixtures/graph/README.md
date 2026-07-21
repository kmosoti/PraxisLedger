# Temporal graph fixtures

`canonical-events-v1.json` is an ordered wrapper around three ordinary evidence-event v1
documents. Ingest each member of `events` through the normal immutable event boundary, then rebuild
with `projection-policy-v1.json`.

The fixture intentionally includes one ordinary `note.recorded` observation. The projection policy
does not map that kind, so it cannot create the tempting `ent_hidden` graph record.

The request fixtures demonstrate the interval boundary from two perspectives. The historical
request sees the original Alpha-to-Beta edge and can continue to Gamma. The current request sees
the replacement edge, the superseded legacy claim, and the explicit modern-versus-hybrid
contradiction. Starting from both Beta and Gamma with `include_inactive` exposes the retracted
Beta-to-Gamma edge without using it for expansion.

`graph_fingerprint` is the checked-in fingerprint of these exact events and this exact policy. A
canonical evidence change makes that identity stale and requires rebuilding plus a new request.
