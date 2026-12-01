# Versioned HTTP source structural checks

This A00 unit checks a defined portion of the existing versioned HTTP sources.
It does not create a backward compatibility promise for internal APIs, approve
an upgrade or establish product/Gate qualification. The original producer
handoff still includes the schema/types, positive/negative or sequence examples,
fake behavior and upgrade impact, followed by consumer verification.

| Source | Version and paths checked on 2026-11-13 | Compared surface |
| --- | --- | --- |
| admin-openapi.yaml | 0.1.0.dev11; 23 paths | All declared paths, including request/response Nexus fields |
| workbench-openapi.yaml | 0.1.0.dev2; 41 paths | All declared paths |
| internal/runtime-control.openapi.yaml | 0.1.0.dev1; 5 paths | All declared paths |
| internal/execution-control.openapi.yaml | 0.4.0.dev1; 9 paths | All declared paths |
| speech-openapi.yaml (explicit mode) | 0.1.0.dev2; 39 paths | All declared HTTP paths, including Nexus paths and fields |

Counts and versions are a dated snapshot; the CLI reads versions from
the actual documents instead of relying on this table. Unimplemented operations
in a source are compared as declarations, not advertised as running services.
The existing OpenAI gate keeps its five standard paths and Nexus exclusion.
The added explicit policy compares all paths and Nexus fields in these four
sources, including inside exclusive variants and repository references.
Those four remain the default selection. The additional speech mode selects only
the final row; its source and scope are reported separately.

## Run and consume the change inventory

```bash
# Export CONTRACT_BASE_REF with the verified baseline commit or ref first.
make contracts-http-changes
uv run python scripts/dev-env/check-http-contract-changes.py \
  --base "$CONTRACT_BASE_REF" --format json
```

The CLI resolves a branch/ref to one immutable commit before reading any source
or reference. Each invocation owns fresh document snapshots. Its text/JSON output
names the baseline, four source versions, findings and unverified scope. A missing
baseline/source, document that fails the required versioned OpenAPI shape, or a
missing, remote/out-of-contract or recursive reference encountered by comparison
cannot silently pass this check. This shape check is not complete OpenAPI document
validation: for example, a missing `info.title` can go unreported. Run the separate
source validation with `make contracts-check` as well. The comparison performs no
network reference loading, runtime API call, permission change or migration.

A source version change is visible in the inventory and never automatically
waives a finding. Version/upgrade descriptions and consumer acceptance remain
required. This tool has no general skip/waiver switch; the only exceptions are
the exact registries for approved operation removals, parameter removals and
response-schema replacements below. Breaking changes need an explicit
version/migration approach under the existing contract handoff process.

## Frozen internal additive promotions

One exact internal request-shape change is allowed: append the optional
`reference_text` property to the `TtsEffectiveParameters` object reached by the
`command` union (the `tts` and `voicevalidation` variants). The allowlist has
two literal entries for the same embedded shape: the HTTP command union in
`contracts/internal/execution-control.openapi.yaml` and the `create_submit`
`execution_request.command` union in
`contracts/internal/coordination-transactions.schema.json`. Each key is exact:
source, operation pointer, variant tags, property name, old value `None`, new
value `string|null`, change kind `append-optional-property`, and the exact
property schema. The proof rebuilds each baseline variant with only that property and
requires exact equality with the current variant; every other variant must be
unchanged. Making the property required, changing its type, adding a different
property, adding it to another variant or schema, or changing any other branch
remains a finding. New entries must add matching negative cases and update the
frozen assertion in `tests/contract/test_internal_additive_promotions.py`.

This proves only that every old valid request remains valid after the optional
property is appended. It does not prove that an old gateway accepts the new
field, that any other consumer is compatible, or that a required/type/enum
change is safe. Only custom commands carry the new property; builtin commands
keep the previous shape without that key. An old gateway rejects a custom
command containing the new property deterministically instead of silently
falling back, while a builtin command remains valid because it never carries the
key; deployment must upgrade gateways before the backend starts emitting it.

## Approved operation removals

A breaking operation removal may be accepted only through the literal
`_APPROVED_OPERATION_REMOVALS` registry in
`scripts/dev-env/check-http-contract-changes.py`. Each key is exact: source,
path, method, baseline version, current version and change kind
(`operation-removed`); the value names the approving issue and reason. Only the
matching `operation removed` finding is filtered from the report. The registry
is not a general waiver: every other finding still rejects, and the target
operation must be present in the baseline and absent from the current source.
An entry is active only for its exact version pair; any other pair leaves the
removal unapproved, so a wrong or reverted version cannot silently authorize it.
At the exact pair, a stale entry or an entry that names a different method
rejects the comparison. A whole path may disappear only when every operation it
declared is individually registered for that exact pair; the path-level finding
is then replaced by one approval per registered operation. A path with any
unregistered operation still rejects. Each approval is printed separately in
text mode and listed in `approved_removals` in JSON mode.

New entries must add matching negative cases and update the frozen assertion in
[`tests/contract/test_approved_http_operation_removals.py`](../../tests/contract/test_approved_http_operation_removals.py).

## Approved parameter removals

A declared parameter may be removed only through the literal
`_APPROVED_PARAMETER_REMOVALS` registry. Each key is exact: source, path,
method, baseline version, current version, parameter location and parameter
name; the value names the approving issue and reason. Only the exact
`parameter removed: <location> <name>` finding is filtered. The entry is active
only for its exact version pair and never covers another parameter, operation,
path or version. A missing finding rejects the entry instead of passing
silently. Each approval is printed as `approved parameter removal:` and listed
in `approved_parameter_removals` in JSON mode. New entries must add matching
negative cases and update the frozen assertion in
[`tests/contract/test_approved_http_parameter_and_response_changes.py`](../../tests/contract/test_approved_http_parameter_and_response_changes.py).

## Approved response-schema replacements

A response body may be replaced only through the literal
`_APPROVED_RESPONSE_REPLACEMENTS` registry. Each key is exact: source, path,
method, response status, baseline version and current version. The value names
the approving issue and reason plus the exact raw baseline and current schema
references. The entry is active only for its exact version pair; the response
must still exist on both sides, the raw schema references must match exactly,
and every response field except `content` and `description` must be unchanged.
Only findings under that exact response pointer are filtered. A request-body,
parameter, header or other-status change still rejects. Each approval is
printed as `approved response replacement:` and listed in
`approved_response_replacements` in JSON mode.

The same registry covers a response body edited in place. An entry matches when
the baseline and the current contract name the response schema exactly as the
entry records, so it covers both an unchanged reference whose body narrows and a
reference retargeted at the declared component that wraps the same document; in
either case it still filters only that exact response pointer for its exact
version pair. The version bump keeps the approval from silently covering a later
change under the same version. New entries must add matching negative cases and
update the frozen assertion in
[`tests/contract/test_approved_http_parameter_and_response_changes.py`](../../tests/contract/test_approved_http_parameter_and_response_changes.py).

## Approved request-bound narrowings

A request bound may be narrowed only through the literal
`_APPROVED_REQUEST_BOUND_NARROWINGS` registry. Each key is exact: source, path,
method, baseline version, current version, component schema, the pointer of the
bound inside that component, the property name, the bound keyword, the old value
and the new value. The value names the approving issue, reason and capability
proof. Only findings on that operation's exact request-body `oneOf` pointer are
filtered.

The registry exists because a narrowing is a real structural change without a
declaration removal: the closed-tagged-object proof only admits optional property
additions, so a shrinking request bound was previously indistinguishable from an
unproven `oneOf` change. Approving it is not a relaxation, and each entry is
constrained on every axis:

- the version pair must match, so the entry never covers a later version period;
- the named component must be reachable from that operation's request body
  through local references, so an unrelated schema carrying the same property
  cannot satisfy it;
- the pointer must end with `properties/<field>`, so the declared property name
  and the declared pointer cannot disagree;
- the numeric direction must shrink the admitted set — `max*` moves down and
  `min*` moves up. A relaxation, a non-numeric value, a type change or any other
  structural edit still rejects;
- the **whole request body must differ by exactly that one bound**. The kernel
  emits a single finding per request body because it inlines every exclusive
  variant before comparing, so proving only the named component would let any
  sibling variant change ride on the entry. The body shape must be unchanged
  everywhere and the only bound difference must sit at the registered field
  inside the registered component, identified by the `$ref(<component>)` marker
  in the surface pointer. A sibling variant narrowing, relaxation, added property
  or any other simultaneous change still rejects; `description` is annotation, so
  documenting the new bound is not a structural change;
- `issue`, `reason` and `proof` must all be present. The proof states why no
  admitted request is lost, so an entry without one is a defect and rejects.

One entry covers **one narrowing per operation request body per change**. Two
real narrowings in the same body cannot share an entry and cannot be registered
together, because the body would then differ by two bounds while a single entry
proves one; that limits a landing to one narrowing at a time. The rejection says
so and names the remedy — register one narrowing per body per change, or split the
change so each narrowing lands on its own. This is a deliberate fail-closed
trade-off: splitting a change or using the next version period stays available,
while approving several simultaneous narrowings with one proof would remove the
per-entry audit trail.

A narrowing that already landed leaves its entry dormant: when the baseline and
the current contract both carry the new bound the entry neither filters nor
rejects, and it never adds a finding of its own — a change the kernel already
tolerates, such as an added optional property, stays approved. A dormant entry
also never covers a change beside it, because dormancy removes nothing: any
finding the kernel raises for that request body still stands. A contract reverted to the old bound makes the entry unbacked and
rejects. Each approval is printed as `approved request bound narrowing:` and
listed in `approved_request_bound_narrowings` in JSON mode. New entries must add
matching negative cases and update the frozen assertion in
[`tests/contract/test_approved_http_request_bound_narrowings.py`](../../tests/contract/test_approved_http_request_bound_narrowings.py).

## Approved response-vocabulary widenings

A response may grow vocabulary — a new code in a `code` enum, a `const` turned into
a closed enum, or a retry rule that becomes per-code — only through the literal
`_APPROVED_RESPONSE_VOCABULARY_WIDENINGS` registry. Each key is the exact finding
string the comparison kernel emits: source, path, method, response status and the
pointer suffix, so an entry covers one line of one response and nothing beside it.
The entry is active only for its exact `(from_version, to_version)` pair and only
in its own source document.

Every key binds the values themselves, because an approval that only recorded "this
pointer changed" would cover any later value at that pointer. A `const` change is
reported as `const value changed: <baseline value> -> <service value>` (for
example `const value changed: 'true' -> ['true', 'false']` when a constant header
becomes a closed enum) and an enum addition as
`enum values added: ['<code>', ...]`. Replacing a reviewed value with a third one
therefore emits a different, unregistered line and rejects; the same shape of
change can only pass after its own value is registered.

A widening is a real structural change without a declaration removal: a client
written against the frozen baseline may meet a value the old declaration excluded,
so the gate rejects it like any other unforeseen change. The registry exists
because some widenings are the intended repair of a wrong declaration, and the
per-entry audit trail is what distinguishes "reviewed widening" from "silently
relaxed": `issue` and `reason` are required, an entry without them is reported
instead of applied, and an entry whose finding the kernel no longer produces stays
silent — the kernel already tolerates it, so it can neither filter nor reject.

The filtering is exact-line: the entry removes only the finding it names, so any
other vocabulary change under the same response, in another response or for
another version pair still rejects. Each approval is printed as
`approved response vocabulary widening:` and listed in
`approved_response_vocabulary_changes` in JSON mode. New entries must add matching
negative cases in
[`tests/contract/test_approved_http_response_vocabulary_changes.py`](../../tests/contract/test_approved_http_response_vocabulary_changes.py),
which also proves every entry still matches a finding of the real comparison.

## Approved shared-vocabulary additions

A value added to a **shared** enum widens every response that enumerates it, and
neither proof above can cover that shape: there is no operation split to admit and no
conditional branch to move. `#1355` adds `engine_unreachable` to `ExecutionErrorCode`,
which nine paths of `contracts/internal/execution-control.openapi.yaml` reference, and
the gate approves it through a fifth whole-diff proof,
`reviewed_shared_vocabulary_admission()`:

- only the reviewed file may change; every other changed file must be semantically
  identical to the baseline once annotations are removed;
- the reviewed pointer grows by exactly the registered value and removes none — a
  second value, a dropped value, or a sibling edit beside it keeps the findings;
- with that one addition normalized away the documents are identical, so the approval
  cannot carry an unrelated change.

A baseline that already carries the value produces no diff at all, so the proof stays
silent rather than pretending to approve something; when the document did change, it
still explains only the findings this change can produce (the enum addition and the
`oneOf` / composed-constraint findings raised where another contract references the
enum), and any other finding keeps both itself and the approval withdrawn. The registry is
`_REVIEWED_SHARED_VOCABULARY_ADDITIONS`; each approval is printed as
`shared-vocabulary admission` and listed in `approved_reviewed_shared_vocabulary` in
JSON mode, with the reason reported in `reviewed_shared_vocabulary_problem` when the
proof fails. New entries must add matching cases in
[`tests/contract/test_approved_shared_vocabulary_admission.py`](../../tests/contract/test_approved_shared_vocabulary_admission.py),
which proves that a second value, a removed value, a sibling semantic edit and a change
in another contract all still reject.

## Approved caller-chosen bound movements

A bound the caller may raise reappears wherever the contract restates the caller's
own choice: a receipt reports `requested`, `effective` and `observed`, and an
`effective_configuration` reports the applied parameters. Raising such a bound
therefore shows up as a response widening even though no client can meet a value it
did not ask for. `#1073` raised `planner.max_chars` from 400 to 4096 for exactly
that reason, and the gate approves it through a proof over the whole diff instead
of a pointer list:

`reviewed_bound_movement()` requires all of the following, and any failure leaves
every finding in place:

- `git diff <base> -- contracts` names exactly the reviewed files;
- each reviewed pointer holds exactly the reviewed old value at the baseline and
  the reviewed new value in the service, so a second widening, a different value or
  a reverted bound never matches;
- with those values aligned, both documents are identical once annotation keys
  (`title`, `description`, `examples`, `$comment`) are removed, so no structural,
  vocabulary or bound change may ride along. Only keys in annotation positions are
  removed: inside a schema name map (`properties`, `patternProperties`, `$defs`,
  `definitions`, `dependentSchemas`) every key is a name, so a property called
  `description` — `VoiceDesignInput` declares one — is compared like any other member
  instead of being deleted from the tree. Member schemas are shaped by
  `_compatibility_shape`, the same rule the comparison uses.

The scope is deliberately the diff, not a path pattern: the approval can only fire
when the reviewed movement is the *only* thing that changed in `contracts/`, which
is a stronger statement than "these pointers may widen". A pointer list would also
approve a later, unrelated change at the same pointer; this proof cannot, because
that change would make the documents differ beside the reviewed bound.

Every contract fence reuses the proof through `apply_reviewed_bound_movement`: the
speech and nonstandard HTTP surfaces, the coordination request/result fences, the
realtime fence and the standard-surface comparison. One shared declaration is
reachable from several contracts, so a single reviewed movement legitimately explains
findings in `admin-openapi.yaml`, `workbench-openapi.yaml`,
`internal/execution-control.openapi.yaml`, the realtime events and the coordination
`create_submit` command. Sharing the proof is what keeps that honest: a fence keeps
its findings whenever anything beside the movement changed.

`contracts-compat` filters through the same proof: `_apply_reviewed_receipt_planner_widenings`
accepts only the three `receipt.{requested,effective,observed}.planner.max_chars`
pointers of `contracts/shared/errors.schema.json`, and only for the exact reviewed
value pair. Every other pointer, value, document or class still rejects.

Each approval is printed as `approved reviewed planner bound widening:` and listed
in `approved_reviewed_bound_movements` in JSON mode; when the proof fails the
speech gate reports why in `reviewed_bound_movement_problem` and on stderr, and
adds no finding of its own. New entries must add matching negative cases in
[`tests/contract/test_approved_tts_receipt_planner_widening.py`](../../tests/contract/test_approved_tts_receipt_planner_widening.py),
which proves that an unrelated response bound widening and an unrelated `error.code`
addition both still reject, and that a contract already carrying the movement needs
no approval.

## Approved response code additions

A deterministic refusal that replaces an over-promising success is a *response
vocabulary addition*: an operation's 422 enum grows one code. `#1080` refuses
`voice_design`, `voice_clone` and `voice_preview` at creation because their Job kinds
declare no stored command kind, so admission writes no attempt or lease and no
dispatch claim can ever match them; the previous `202` committed a Job that stayed
`pending` for good. The speech surface reports every grown response enum, and the gate
approves those findings through a second proof over the whole diff instead of a
pointer list:

`reviewed_vocabulary_addition()` requires all of the following, and any failure leaves
every finding in place:

- `git diff <base> -- contracts` names exactly the reviewed file;
- each reviewed enum holds exactly the reviewed code as its only added value, removes
  nothing, restates nothing and keeps the previously declared values in place; an
  integer pointer part addresses an `allOf` branch, while a mapping key written as
  `"1"` stays a name;
- a reviewed response split is admitted only when the operation's 422 pointed at the
  shared response at the baseline, points at the reviewed response in the service,
  and the reviewed response is the shared one plus that code. The preview operation
  cannot share the candidate response with `validateVoiceDraftRevision`, which
  commits a dispatched `voice_validation` Job and must not enumerate a code it cannot
  answer;
- with the added values removed, the split response deleted and the shared reference
  restored, both documents are identical once annotation keys are removed at schema
  position — the same name-map rule as the movement proof above.

The registry sits beside the movement proof (`_REVIEWED_CODE_ADDITIONS`,
`_REVIEWED_RESPONSE_SPLITS`), and the speech HTTP surface consults it immediately after
the movement proof, so a diff is approved only by the proof it actually is. Each
approval is printed as `approved reviewed response code addition:` and listed in
`approved_reviewed_code_additions` in JSON mode; when the proof fails and findings
remain, the gate reports why in `reviewed_code_addition_problem` and on stderr, and
adds no finding of its own. New entries must add matching cases in
[`tests/contract/test_approved_undispatchable_job_kind_codes.py`](../../tests/contract/test_approved_undispatchable_job_kind_codes.py),
which proves that an unreviewed code, a removed value, a permuted vocabulary, a
narrowed sibling constraint, a second contract file, a tampered split response and a
re-pointed second operation all still reject, and that a contract already carrying the
additions needs no approval.

The standard-surface `contracts-compat` gate is unaffected: the refused kinds live on
Nexus paths, which that scope does not walk.

### A reviewed stop-evidence admission

`#1301` fixes an execution that finished without ever reaching the engine: the audio
held no speech, the stage issued zero engine requests, so no terminal answer can
exist, and the completion path quarantined a finished execution while it still held
its lease. The third proof is `not_dispatched`, which the terminal-status contract has
to admit on a `succeeded` execution; the branch that pinned `stop_evidence_kind` to a
single `const` therefore has to move as well, and a conditional-branch edit is exactly
what this gate refuses to accept implicitly.

`reviewed_stop_vocabulary_admission()` is a fourth proof over the whole diff, and any
failure leaves every finding in place:

- `git diff <base> -- contracts` names only the reviewed file and any file that is
  unchanged once annotation keys are removed;
- the reviewed vocabulary pointer gains exactly the reviewed value and removes
  nothing;
- the reviewed branch moves from `const` on one value the same enum still declares to
  an `enum` of exactly that value plus the reviewed one, and carries no other
  keyword;
- with the vocabulary and the branch restored to their baseline shapes, both
  documents are identical once annotation keys are removed at schema position.

The registry sits beside the other proofs (`_REVIEWED_STOP_VOCABULARY_ADMISSIONS`,
`reviewed_stop_vocabulary_admission()`, `apply_reviewed_stop_vocabulary_admission()`).
The speech surface consults it immediately after the response-field proof, and the
coordination request and result surfaces (`contracts-coordination-requests`,
`contracts-coordination-results`) consult it after their movement proof, because
`VerifiedStopEvidence.evidence_kind` references the same vocabulary. Each approval is
printed as `approved reviewed stop-evidence admission:` and listed in
`approved_reviewed_stop_admissions` in JSON mode; when the proof fails and findings
remain, the gate reports why in `reviewed_stop_admission_problem` and on stderr, and
adds no finding of its own. New entries must add matching cases in
[`tests/contract/test_approved_stop_vocabulary_admission.py`](../../tests/contract/test_approved_stop_vocabulary_admission.py),
which proves that a third admitted value, a dropped original value, a branch that
stops admitting the value, an extra branch keyword, a sibling constraint, a second
contract file and an annotation beside the change are each handled as documented.

## What the check establishes

The existing directional comparison kernel is reused: reject known request
narrowing and response guarantee loss, including removed paths/operations,
new required parameters, removed request/response media or response statuses,
required response headers, object fields, supported types/enums/constants,
defaults (except the narrow permanent-placeholder and exact capability-promotion
notices below), formats,
bounds and boolean schemas. Supported conditional/composed
changes require explicit proof rather than being assumed safe. Unchanged
repository references are resolved against their own old/current document trees;
Nexus fields are included throughout this mode. Boolean reference targets retain
the sibling intersection: true leaves adjacent constraints effective, false stays
unsatisfiable, and annotation-only edits do not change acceptance.

Literal comparisons distinguish JSON booleans from numbers, including nested
`const`/`enum` values, defaults and composed constraints. Equal JSON numbers such
as `1` and `1.0` remain equivalent at value-comparison sites; the existing exact
subtree proof for response intersections stays conservative. Literal objects are
data: keys such as `description`, `$ref` or `properties.nexus` inside them are not
interpreted as schema annotations, references or extension exclusions. The
annotation rule holds inside conditional branches too: `if`/`then`/`else`, `not`,
`contains` and `prefixItems` are compared with annotations removed at schema
position, so re-annotating a shared definition that is also reached through a
conditional is not a finding, while any constraint change there still is.
`dependentRequired` stays exact because its keys are literal property names, not
schema positions. `dependentSchemas` and `unevaluatedProperties` are
schema-valued yet still compared as exact trees wherever this kernel compares the
keyword directly — beside a conditional, not inside one, where the branch's own
shaped comparison governs instead. An annotation-only edit there is therefore
still a finding even though it cannot change acceptance: deliberately stricter
than the conditional branches. Only the branch keywords were relaxed, because
only they carry the re-annotated shared envelope; a regression case pins that the
stricter direct comparison stays a finding instead of drifting into the
annotation rule. The
OpenAI policy still excludes schema properties named `nexus`, including when
checking overlapping constraints beside a reference.

The policy selection, not a mutable global path list, separates this mode from
the OpenAI standard gate. Original OpenAI regression cases continue to use its
existing defaults. The new regressions include all four path namespaces,
plain/exclusive Nexus changes, frozen external references, a branch moving during
comparison, version bumps that cannot hide changes, and invalid/unprovable inputs.

### Replacing the central placeholder 503

`#473` declares every unimplemented operation with the shared
`OperationNotImplemented` response. Its required `Cache-Control: no-store` and
`X-Should-Retry: false` headers describe "permanently unimplemented"; they are
not a runtime guarantee for an operation that ships. The directional comparison
would otherwise reject every promotion.

One structural exception is limited to a raw baseline response that is exactly
`$ref: "#/components/responses/OperationNotImplemented"` with no sibling keys, at
status `503`. The replacement must still:

- be an inline response object rather than a `$ref` to a shared component,
  because a shared 503 could carry guarantees declared for another operation;
- declare a required `Cache-Control` header whose schema allows only the
  `no-store` directive. Each `const`/`enum` value is split on commas, stripped
  and compared case-insensitively, and every non-empty token must be exactly
  `no-store`; each value in an `enum` list must carry it. `x-no-store`,
  `no-store-please`, `no-store, max-age=0` and `No-Store, public` name another
  directive or add a cacheable one and are rejected, as is a non-string value.
  A placeholder response reports an unavailable capability, so a replacement may
  not soften it into a publicly cacheable response. The header schema may be a
  repository `$ref`; an external, broken or value-less schema cannot be verified
  and is rejected;
- declare a required `X-Should-Retry` header whose schema allows only `"true"`:
  the value, not just the name, is the retry signal, and `false` still means
  "do not retry". An equivalent `enum: ["true"]` is accepted;
- keep an `application/json` body composed with `allOf` that references
  `#/components/schemas/ErrorResponse`; and
- declare no `operation_not_implemented` in the body's `error.code` `enum` or
  `const`: a replacement that keeps that literal still says the operation is
  permanently unimplemented.

The `error.code` check resolves repository `$ref`s, so a shared component
cannot hide the literal at the `allOf` branch, at `error`, or at
`error.properties.code`. An external or broken reference makes the body
unjudgeable and is rejected instead of assumed safe; `anyOf`/`oneOf`
alternatives are likewise refused because a union cannot be read as one conjunct.

Each violated rule is reported separately as `placeholder 503 replacement ...
<rule>`. An unchanged placeholder reference stays valid only while the shared
`OperationNotImplemented` component still declares a required `Cache-Control`
limited to `no-store`, a required `X-Should-Retry` limited to `"false"`, the
`allOf`/`ErrorResponse` body, and body constants that are exactly
`error.code: operation_not_implemented`, `error.type:
service_unavailable_error` and `retryable: false`. Conjuncts intersect, so the
shared `ErrorResponse` may allow every error type while the inline body narrows
it to the placeholder type; weakening any of the three constants is reported as
`placeholder 503 response ...` for every operation that still points at it.
All other responses keep the unchanged directional rules, including the existing
`const` and composition comparisons: a 503 that was not exactly the placeholder
reference (including a placeholder `$ref` with siblings) is compared normally. A
version bump remains no waiver. The positive and negative cases live in
`tests/contract/test_http_contract_changes.py`.

### Request defaults on a permanent placeholder

An operation whose baseline declares the permanent placeholder is never served by
this deployment, even when the baseline also lists 2xx responses, so no consumer
can depend on its request default. When the frozen baseline operation's `503` is exactly
`$ref: "#/components/responses/OperationNotImplemented"` with no sibling keys,
and that shared component's declared `error.code` is exactly the literal
`operation_not_implemented` (resolved through repository `$ref`s), a request-body
`default` change is recorded as a `notice` instead of an issue. The check stays
green; the notice is written to stderr, so `--format json` keeps stdout
parseable.

The exemption is deliberately narrower than the placeholder replacement rule:

- it covers only request-body schema nodes; parameters, response schemas and
  response headers keep the ordinary default comparison;
- it covers only `default` (value or presence). `type`, `enum`, `const`,
  `required`, `format`, bounds, composition and every other keyword are still
  compared normally, so a placeholder operation that also narrows `publish` to
  an enum or changes its type is still rejected;
- it is inferred from the baseline 503, never from `operationId`, a path or a
  hardcoded list. A new operation has no baseline and cannot qualify;
- a baseline operation whose 503 was already replaced by an inline retryable
  shape, or that declares any other 503, does not qualify: it may have shipped,
  so its request default may already be load-bearing.

Removing the placeholder proof, accepting any 503 as proof, or letting the
exemption swallow the rest of the schema comparison each turns a positive case
red in `tests/contract/test_http_contract_changes.py`.

### Exact request-default capability promotions

A baseline operation may have shipped one exact request property whose default
selected a capability the operation itself declared absent through a stable 4xx
`error.code`. Enabling that capability changes what the omitted property means,
so the request-body `default` change must not be treated as a silent regression.
The kernel keeps a literal whitelist of `(path, method, media type, property)`
entries, each with the exact baseline code and the exact old and new value. A matching entry
produces a `notice` on stderr instead of an issue.

The exemption is deliberately narrower than the operation:

- a different property on the same operation is still compared normally, even
  when the operation declares the code;
- a different operation, path or method never inherits another operation's
  entry, even if it declares a similar `*_not_supported` code;
- the direction is fixed: the reverse default change, a missing default, or any
  other old/new value is an issue;
- only request-body `default` is covered. Response defaults, parameters,
  `type`, `enum`, `const`, `required`, `format`, bounds, composition and
  response statuses are still compared normally.

Deleting the pointer/value check, dropping the exact code proof or accepting the
reverse direction each turns a negative case red in
`tests/contract/test_http_contract_changes.py`.

## What remains outside this unit

This is an intentionally partial structural detector. Not every JSON Schema
vocabulary feature, added status/media, serialization setting or security scheme
change is classified. A zero result never proves full schema-language inclusion.
Standalone JSON protocols, WS/event timing, epoch/credit/gap, authorization meaning,
fencing/budget/stop effects, upgrade/migration and real client/server qualification
still require their original source change list, examples and consumers.
No source DTO, version, default, route, role, database or deployment changes in
this unit. The complete A00 package and cross-team Gates remain open.

PR CI runs this additional check in the existing Python job against the fetched
base. Existing protected check names, six database partitions, conditional Node
prerequisites and complete/disjoint report verification remain unchanged.

## Runtime refusals the declarations do not list

The inventory compares declarations; it does not prove that a running operation
answers only the responses it declares. An operation can answer a status its list
omits — no `500` at all, or a `400`/`408`/`413`/`415`/`503` it never listed — and
adding that declaration afterwards is one of the changes left unverified above.
A green inventory is therefore not evidence that a client of an incomplete
operation receives the contract's error envelope.

The workbench HTTP layer keeps that guarantee independent of the declarations.
Every refusal is built from the static error table and validated against
`ErrorResponse`; the operation's response declarations are checked afterwards. A
mismatch answers the same status, `code` and correlation in a
declaration-independent envelope that preserves `Cache-Control: no-store`,
`X-Request-ID` and `X-Should-Retry`, instead of letting the failed check escape as
a bare `text/plain` 500 from the ASGI host. The mismatch is logged with the
operation, `code` and `request_id`, and an unhandled failure logs the original
exception's `repr`, so the missing declaration stays visible without returning
exception text to the caller. `tests/unit/backend/test_workbench_http_error_fallback.py`
pins the assistant-turn, book-export and render-generation surfaces, whose
operations declare no `500`.

That coverage is per surface, so the inventory is no longer the only CI signal for
an incomplete declaration list: `tests/unit/backend/test_workbench_http_degradations.py`
sweeps every routed operation (read from the live app) against every failure class
its router names and freezes the `(operation, status)` pairs that today answer from
the declaration-independent envelope. Adding an operation, a handler branch, a
status in the error table or a declaration changes that set, and the test fails
until the declarations and the registry agree — a new pair must be registered with
the issue that closes the gap, and a pair that a declaration closed must be
deleted. The sweep injects at the router's boundaries rather than reproducing a
deployment: it states which statuses an operation's handler can answer, not which
exceptions production sends it.

A fixed injection matrix cannot see a branch added for a type it never raises, so two
source-level checks in the same module close that path: every branch that answers a
status must catch a type the matrix raises, and every refusal code a router names as a
literal must be declared for the operations that router dispatches, or already
registered. Because the registry follows the handler chains rather than production
traffic, its size measures the declaration surface the fallback covers, not the number
of real gaps.

## Explicit complete speech HTTP selection

```bash
make contracts-speech-changes
uv run python scripts/dev-env/check-http-contract-changes.py \
  --base "$CONTRACT_BASE_REF" --surface speech --format json
```

This mode selects every HTTP path in `speech-openapi.yaml`, including the Nexus
resource surface and Nexus fields on standard paths. Its inventory reports the
source's real version; JSON output also includes the current path count. The default CLI and
`contracts-http-changes` retain the four-source selection and text/JSON output.
The separate OpenAI comparison retains its five standard paths and extension
exclusion; this extra structural check adds no formal OpenAI compatibility
promise.

The named real-source counterexample removes `/v1/nexus/assets`: the standard and
four-source comparators do not report that path removal, while explicit speech
selection rejects it. This demonstrates a comparator selection gap, not a claim
that generated drift, SDK compilation or the entire old CI would pass. A
referenced document also does not imply every path or standalone JSON root was
previously compared.

The same immutable baseline, source version inventory, directional request and
response checks and closed repository references are reused. A version bump is
not a waiver. Positive controls retain annotations and new paths. Missing sources,
versions or unprovable references cannot silently fall back to checking four
other documents. Existing source validation, examples and consumer tests remain
necessary. The general schema/serialization/status/media/security/WS and real
qualification limits above apply to this mode too. CI runs it as an explicit
step in the same Python job; no status name, partition or runtime permission changes.

### Narrow request proof for closed tagged objects

The full-field HTTP policy can prove one additional request-only case rather
than rejecting every changed `oneOf` tree. Both resolved parents must retain
`unevaluatedProperties: false`; their other constraints must be identical. The
parent permits only `oneOf`, that closure, an optional object type and unchanged
OpenAPI discriminator metadata. The proof derives actual required string
`const`/finite `enum` tags from each branch's object declarations and `allOf`
conjuncts. Tags must be nonempty, pairwise disjoint and unchanged, with every old
branch matched to exactly one new branch. Array order and schema/path names do
not establish identity; discriminator metadata alone supplies no proof.

Before this proof, both sides must certify a conservative dialect envelope over
the original OAS document and **all** repository documents loaded by its reference
resolver. Only a resource with `openapi: "3.1.0"` whose complete document envelope
passes the existing dependency's bundled OAS 3.1 meta-schema receives an OAS
default. This local structural check does not follow the document's references,
fetch dialects or establish full OpenAPI semantic validity. An ordinary `openapi`
annotation, even alongside `info` and `paths`, cannot certify a bare schema as an
OAS document. Resource identity is independent of filename and extension.
Such an OAS document defaults to the OAS 3.1 base dialect; explicit defaults
may select that canonical URI or the canonical JSON Schema Draft 2020-12 URI.
A referenced bare JSON Schema must explicitly declare one of those dialects;
it does not inherit the referring OAS document's default. Its ordinary `openapi`
and `jsonSchemaDialect` fields remain annotations. Every `$schema`
declaration in these original snapshots must also name one of those dialects.
Draft 7 ignores `unevaluatedProperties`, so its false literal cannot establish
closure. Unknown/missing dialect context cannot establish it either.

This envelope is intentionally conservative: any unsupported declaration in a
loaded document, including unused definitions or literal data, disables this
proof. It does not infer mixed-dialect resource scopes or erase ancestor/target
declarations when resolving a fragment. A supported `$ref` sibling cannot mask
an unsupported target. The existing structural rejection remains in force when
the envelope is not certified. These rules follow the dialect boundaries in
[OAS 3.1.0 §4.8.24.2.3](https://spec.openapis.org/oas/v3.1.0.html#specifying-schema-dialects).

Matched branches retain every existing property predicate, required name and
conjunct. Only optional property declarations for names absent from **all** old
conjuncts of that branch can be added. An old valid object cannot contain such a
name: the selected old branch never evaluates it, and the parent rejects
unevaluated names. The added declaration therefore never runs on an old valid
input. Its validity and evaluated property names remain unchanged, while the
required disjoint tags retain exactly one successful branch. This establishes
`Old ⊆ New` for this subset without treating zero structural findings as a
general schema inclusion proof.

At the affected object level, additional/pattern properties, patterns,
dependencies, conditionals, `not`, property counts, other evaluation keywords,
unknown keywords and unsupported composition fail closed, even when unchanged.
Branch-local `unevaluatedProperties` is unsupported. The one supported closure
is the unchanged false parent; open or schema-valued closures are rejected.
Existing field-value schemas (including scalar regex predicates) remain exact
opaque subtrees, and a new optional field's value schema is not evaluated on any
old valid input. No regex-language inclusion or arbitrary evaluation proof is
attempted. Unresolved/dynamic/recursive references cannot use this proof.

Responses, the original OpenAI policy, arbitrary branch widening/removal, tag
changes and other `oneOf` transformations retain their existing conservative
checks. Independent regressions retain the integer overlap witness, use a
different path/tag/field vocabulary, exercise rejected constraints and verify
old/new request acceptance with Draft 2020-12 validators and, for selected speech
requests, the generated Python parser.

## Separate realtime runtime selection

The [declared realtime constraint check](realtime-contract-change-checks.md)
compares the public event root, all declared members, PCM and the generated
transcription projection with a conservative constraint-identity policy. It
leaves the five checks above unchanged; its result does not extend HTTP/OpenAI
compatibility promises or establish event timing/real consumer qualification.
