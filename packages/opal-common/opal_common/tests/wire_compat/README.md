# wire_compat — the pydantic v1 wire contract, asserted forever

Released `opal-client` is still **pydantic v1** — `0.9.9-rc.2`, the newest tag,
pins `pydantic[email]>=1.9.1,<2`. Clients upgrade on their own schedule, so a
pydantic-v2 server publishes to, and is posted to by, v1 peers for as long as
any un-upgraded client is deployed.

Ordinary unit tests cannot see a break there, because they exercise both sides
at the same version. This corpus pins the v1 wire form so the v2 tree is
asserted against a peer it can no longer import.

```
payloads.py                the corpus: inputs only, no pydantic import
payload_builders.py        cases built as INSTANCES (subclass-in-parent-field)
canon.py                   type-preserving rendering of a python-mode dump
generate_golden.py         run ONCE under pydantic v1 to capture golden/
golden/*.json              the contract - one file per case
wire_compat_test.py        what CI runs
enum_inventory_test.py     new enum-bearing models must be covered or excused
provider_shapes.py         v1-era third-party provider shapes
provider_conformance.py    runs them under either version; --compare builds the matrix
provider_conformance_test.py  pins the v2 column in CI
redis_roundtrip.py         cross-version Scope persistence (driver, needs Redis)
run_redis_roundtrip.sh     orchestrates both directions in one command
```

Related, outside this directory:
`opal-client/opal_client/tests/opa_argv_real_binary_test.py` hands the argv
OPAL generates to the **real** `opa` binary. CI installs a pinned `opa` in the
unit job, so those assertions run on every leg of its Python matrix — which
is what makes them able to catch a version-gated regression. Without a
binary on `PATH` they SKIP rather than pass.

## What each case asserts

| assertion | direction | catches |
|---|---|---|
| `test_serializes_as_pydantic_v1_did` | v2 → v1 peer | a v1 client can still read what a v2 server emits |
| `test_parses_what_pydantic_v1_emitted` | v1 peer → v2 | a v2 server still accepts what a v1 client sends |
| `test_python_mode_dump_matches_pydantic_v1` | internal | enum/Path/Url objects surviving a dump |
| `test_published_payload_is_json_serializable` | internal | `json.dumps` on a dump |

Equality is on the **parsed JSON document**, not the byte string — key order is
not part of any wire contract and no JSON parser can observe it.

### Why python mode is asserted separately

`model_dump_json()` unwraps enums, datetimes and `Path`s whatever the model
config says. A JSON-only corpus therefore **cannot see** the trap that broke
inline OPA startup and left non-serialisable publish payloads: under v2
`use_enum_values` fires at *validation* time and defaults are never validated,
so `model_dump()` in python mode hands back the enum **member**.

`canon.py` renders a python-mode dump into a JSON-safe structure that keeps the
type visible, so `'get'` vs `HttpMethods.GET` is an ordinary readable diff:

```
'get'             ->  "get"
HttpMethods.GET   ->  {"__enum__": "HttpMethods.GET", "value": "get"}
PosixPath('a/b')  ->  {"__path__": "a/b"}
```

## Regenerating the goldens

**Do not regenerate them from this tree.** They are the *pre-migration*
contract; capturing them under v2 would assert v2 against itself and prove
nothing. `generate_golden.py` refuses to run under v2 for that reason.

```bash
# from a checkout of a PRE-MIGRATION commit (pydantic v1)
git worktree add /tmp/opal-v1 <pre-migration-sha>
cd /tmp/opal-v1 && python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python <this-tree>/packages/opal-common/opal_common/tests/wire_compat/generate_golden.py \
    --out <this-tree>/packages/opal-common/opal_common/tests/wire_compat/golden
```

The generator imports `payloads.py` from **this** tree and `opal_common` from
the v1 checkout, so both sides see identical inputs.

## Adding a case

Add a `Case` to `payloads.py` whenever a model reaches the wire — published to
clients, served by a route, persisted to Redis, or posted back by a client —
then regenerate. `test_corpus_covers_every_golden` fails if a golden has no
case (it would silently stop being asserted) or a case has no golden.

Pin anything non-deterministic (uuids, timestamps) in the payload. A golden
that changes run to run cannot be compared.

A dict payload can only ever validate into the field's **declared** type, so it
cannot exercise a subclass instance assigned to a parent-typed field — the gap
that hid `periodic_update_interval` disappearing from every callback report. For
that, add a builder to `payload_builders.py` and name it in the case's
`builder=`; the instance is then constructed rather than validated.

## Accepted deltas

A difference we have decided to keep goes in `ACCEPTED_DELTAS` **with the
evidence that established it is safe** — not just a claim that it is. Nothing
is tolerated silently.

Entries are keyed by `(case, assertion, path)`, so an exemption written for a
python-mode dump cannot also switch off the JSON-wire assertion at that path.
All but one entry are python-mode only; the exception is
`access_token.details.expired`, an accepted **JSON-form** difference (`+00:00`
vs `Z`) whose entry records the measurement showing a v1 peer parses both to the
same instant. Every other JSON-form assertion passes, so the wire is otherwise
unchanged.

## New opt-in fields: absent while default

`ACCEPTED_DELTAS` can't take an *added* field (`Accepted.matches` only takes
`changed` deltas, and `test_exemption_suppresses_only_its_documented_transition`
keeps it that way). A field added after the v1 contract instead stays off the
wire while it holds its default: list it in the model's
`_omit_when_default_fields` and base the model on
`opal_common.schemas.wire_defaults.OmitNewFieldsWhenDefaultMixin`. Its dumps are
then byte-identical to v1 while the feature is off, so the goldens don't change;
a v1 reader that doesn't find the field gets its default. Only an opt-in field
whose default means "off" belongs there: a peer that predates the field can't
honor it once set. `coerce_config_model_to_dict` (the `dict(model)` path for
config models) applies the same rule. `wire_defaults_test.py` covers the mixin
and the field set to a non-default value.

## Scope persistence (`run_redis_roundtrip.sh`)

`Scope` is the only OPAL model that is **persisted** rather than sent — it lives
in Redis under `permit.io/Scope:*`. During a rolling upgrade both versions read
the same keyspace, so it has to work in both directions, and a rollback depends
on the second one:

```bash
./run_redis_roundtrip.sh /path/to/pre-migration/venv/bin/python
```

It brings up its own Redis, runs v1→v2 and v2→v1 through the real
`ScopeRepository` and `RedisDB._serialize` (not just the model), and tears down.
`0 PASS · 1 FAIL · 2 INVALID RUN`, where INVALID means a precondition was unmet —
an unreachable Redis, or a writer and reader on the same major version, which
would assert nothing.

Not part of CI: it needs Redis and two interpreters.

## What this does not cover

- **behaviour**, only serialisation. A field that serialises identically but is
  interpreted differently downstream passes here.
- **third-party fetch providers**, whose models live outside this repo.
- **the live fleet.** For that, point the OPAL staging bed (60 real
  `opal-client:0.9.6` PDPs — pydantic v1) at a v2 server and run its integrity
  checker, which reads data back out of each PDP's own OPA store.
