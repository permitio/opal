# OPAL Scopes

OPAL Scopes allows OPAL to serve different policies and data sources,
serving them to multiple clients. Every scope contains its own policy and
data sources. All clients using the same Scope ID will get the same policy
and data.

Scopes are an easy way to use OPAL with multiple Git repositories
(or other sources of policy), and are a core feature to enable using
OPAL itself as a multi-tenant service.

Scopes are dynamic, and can be created on the fly through the scopes
API (`/scopes`)

## Setting up scopes

> #### Prerequisites
>
> Scopes are supported in OPAL 0.2.0 and above. Use the
> [provided docker compose example](https://github.com/permitio/opal/blob/master/docker/docker-compose-scopes-example.yml)
> to quickly get started.
>
> The server must be started with the environment variable
> `OPAL_SCOPES=1`.
>
> The scope clones are kept under
> [`OPAL_BASE_DIR`](/getting-started/configuration#opal_base_dir), which two
> running servers must not share: at each start, the pre-fork scope preload
> removes the lock files and partial packs in every clone there, whichever
> server's git op left them, and the lock files (`.<clone>.lock`) beside
> clones that are no longer there, and logs `Removed <n> lock files of clones
> no longer in <path>`.
>
> One clone may take up to 5 GiB on disk
> ([`OPAL_SCOPES_GIT_MAX_CLONE_BYTES`](/getting-started/configuration#opal_scopes_git_max_clone_bytes)):
> a clone or fetch that takes it past that is stopped while it downloads, and
> its source is backed off. What all the clones take together is not limited
> by default. On a volume of a fixed size, such as a Kubernetes `emptyDir`
> with a `sizeLimit`, set
> [`OPAL_SCOPES_GIT_MAX_TOTAL_CLONE_BYTES`](/getting-started/configuration#opal_scopes_git_max_total_clone_bytes)
> to about 80% of that size: the free-space floor
> ([`OPAL_SCOPES_GIT_MIN_FREE_BYTES`](/getting-started/configuration#opal_scopes_git_min_free_bytes))
> reads the free space of the filesystem, which for such a volume is the node
> disk's, and cannot see the volume's limit.
>
> A damaged clone is replaced: it stays until its new clone is complete, and its
> scopes on the branches that can still be read are served from it meanwhile.
> Both take room for that time. When these limits leave no room for both, the
> damaged one is deleted first, with a WARNING (`Deleting invalid repo`), and
> its scopes have no policy until the new one is there.

### Use a REST API call to create or change a scope

In this scenario, we create two different scopes (_internal_ and _external_),
that, for example, can be used for an internal and external facing app.
The _internal_ scope uses policies located in the _internal_ directory,
and _external_ uses policies defined in the external directory. We can set
different directories, different branches, different repositories, and any
other setting.

The authorization used in this example are GitHub Personal Access Tokens that
can be [generated here](https://github.com/settings/tokens). `$OPAL_TOKEN` is a
`datasource` token the server issued (see
[Triggering Data Updates](/tutorials/trigger_data_updates#first-you-need-to-obtain-a-data-source-identity-token-jwt));
with authentication off, leave the `Authorization` header out.

```bash
curl --request PUT 'http://opal_server:7002/scopes' \
--header 'Content-Type: application/json' \
--header "Authorization: Bearer $OPAL_TOKEN" \
--data-raw '{
  "scope_id": "internal",
  "policy": {
    "source_type": "git",
    "url": "https://github.com/company/policy",
    "auth": {
      "auth_type": "github_token",
      "token": "github_token"
    },
    "directories": [
      "internal"
    ],
    "extensions": [
      ".rego",
      ".json"
    ],
    "manifest": ".manifest",
    "poll_updates": true,
    "branch": "main"
  },
  "data": {
    "entries": []
  }
}'
```

```bash
curl --request PUT 'http://opal_server:7002/scopes' \
--header 'Content-Type: application/json' \
--header "Authorization: Bearer $OPAL_TOKEN" \
--data-raw '{
  "scope_id": "external",
  "policy": {
    "source_type": "git",
    "url": "https://github.com/company/policy",
    "auth": {
      "auth_type": "github_token",
      "token": "github_token"
    },
    "directories": [
      "external"
    ],
    "extensions": [
      ".rego",
      ".json"
    ],
    "manifest": ".manifest",
    "poll_updates": true,
    "branch": "main"
  },
  "data": {
    "entries": []
  }
}'
```

`PUT /scopes` refuses, with 422, and stores nothing for, a `scope_id` that
holds `:data:` or `:policy:`, or ends in `:data` or `:policy`. A scope's topics
are `<scope_id>:policy:...` and `<scope_id>:data:...`, and the server takes the
text before each `:policy:` and `:data:` in a topic for a scope the topic
belongs to, so such an id's topics would also be another scope's, and a client
whose token lists only that scope could not subscribe to them. The `Scope`
model of `opal_common` (`opal_common.schemas.scopes`) refuses such an id too,
so code that builds a scope with one gets a `ValidationError`. A scope stored
with such an id earlier is still read and served, and can be deleted, but not
changed with a `PUT`.

`PUT /scopes` refuses, with 422, and stores nothing for, a branch name that
`git check-ref-format --branch` refuses, since such a scope can't follow a
branch: an empty name, a revision expression (`x~1`, `x^`, `x@{1}`, `a..b`,
`x:y`), a name starting with `-`, `HEAD`, or a name with a space, a control
character, `*`, `?`, `[`, a backslash, `//`, `.lock`, or a leading or trailing
`/` or `.` in it. A scope stored with a name that cannot be a ref (`x~1`)
before this release gets 409 from `GET /scopes/<scope_id>/policy` at once,
clone or no clone, and is read as a scope whose branch is missing until it is
changed. One stored with `HEAD` still gets the branch that was the remote's
default when its clone was made. Each fetch for it asks for every branch of the
repository, and the [regular check](#remote-check) finds no new commit for it:
name the branch instead. A scope's branch is looked up by its exact name,
`refs/remotes/origin/<branch>`, so a tag of the same name is never served in
its place. A scope whose branch is not on the remote gets no policy
(`GET /scopes/<scope_id>/policy` answers 409), and the server logs
`Did not find target branch on remote: <branch> (<url>)` at ERROR the first
time for a branch of a clone, then at DEBUG until a sync finds the branch
there again (`Found target branch on remote again: <branch> (<url>)`, at
INFO); `opal_server.scopes.missing_branches` counts each, a sync pass once for
each branch of each clone. A branch deleted on the remote
after the server fetched it is still served at its last commit, unless
[`OPAL_SCOPES_GIT_FETCH_PRUNE`](/getting-started/configuration#opal_scopes_git_fetch_prune)
is on or a new branch needs its name: git cannot hold `release` beside
`release/1.0`, so once `release/1.0` takes its place a scope on `release` gets
no policy until it names another branch.

The server reads a scope's branch from the clone's remote-tracking branch of
that name and nothing else: a tag named like it (`origin/<branch>`, fetched
with the repository or not) is never served in its place.

### A policy file that is not UTF-8 {#not-utf8}

A policy is sent as JSON, which holds only UTF-8 text. When the last commit of a
scope's branch has a policy file (one that the scope serves) whose path or contents
are not UTF-8, `GET /scopes/<scope_id>/policy` answers 409 and names the commit. The
server logs which file it is at ERROR, at most once in 10 minutes for a scope on each
worker, with the bytes that are not UTF-8 written as `\xe9`. It never serves the policy
without that file, since a rule in it may be one that denies.

The scope's clients keep the policy they have, and a new one has none. They are told to
fetch the policy when a commit fixes, renames or deletes the file, or when a `PUT`
leaves it out of the [files the scope serves](#scope-filters). Without scopes,
`GET /policy` answers the same way for the policy repo.

### Reading scopes

`GET /scopes` and `GET /scopes/<scope_id>` return scopes without their git
`auth`, with any credentials in the policy URL and in each data entry's URL
masked (`https://***@git.example.com/...`, `?token=***`), and every string value
in an entry's `config` and inline `data`, at any depth, replaced by `***`
(headers, a connection string, a nested token). The keys and the structure of
both stay, and so do their non-string values, the top-level `fetcher` of
`config`, the fetch provider's name, and the `op`, `path` and `from` of a JSON
patch. A scope read from them and sent back with `PUT /scopes` stores those
masked values; the stored scope, and the entries `GET /scopes/<scope_id>/data`
serves its clients, keep the real ones.

### Keep an older version of a scope from replacing a newer one {#scope-revision}

Two `PUT /scopes` of one scope can arrive in another order than they were sent:
one is retried, or they go to two servers. The one that arrives last wins, also
when it is the older one. Since 0.10.2 a scope can carry a `revision`, a whole
number from 0 to 9223372036854775807 (2^63 - 1) beside `scope_id`, `policy` and
`data`, that whatever writes the scopes raises with each version of the scope, for
example the time of the change or a row's version in a database:

```json
{ "scope_id": "internal", "revision": 10, "policy": { "...": "..." } }
```

| The stored scope has | The `PUT` has | What happens |
| --- | --- | --- |
| `revision` 10 | `revision` 9 | Ignored: `200` with `{"ignored": true, "revision": 10}`. Nothing is stored, and no client is sent the older data. The stored scope's repository is fetched, and its clients are told of its policy and sent its data entries again: the `PUT` may repeat one that failed after it was stored. The server logs it at INFO and counts [`opal_server.scopes.put_ignored`](/tutorials/monitoring_opal#scope-git-metrics). |
| `revision` 10 | `revision` 11 | Stored, `201` |
| `revision` 10 | `revision` 10 | Stored, `201`. Taken for a repeat: the repository is fetched, and the scope's clients are told of its policy and sent its data entries again, whether anything changed or not |
| `revision` 10 | none | Stored, `201`; the scope keeps `revision` 10 |
| none | any, or none | Stored, `201` |

- The number is compared and the scope stored in one step in Redis, so this also
  holds for two servers that get two `PUT`s at the same moment. While other
  requests keep changing the scope, a `PUT` tries 5 times and then answers `503`
  with `Retry-After: 1`: nothing was stored, so send it again. The step is a
  script: a Redis user limited by an ACL needs the `EVAL` command for it.
- A `PUT` with a number can also answer `503` with `Retry-After: 5`
  [after the scope was stored](#a-scopes-data-sources): its data entries have
  reached no client yet, and the same `PUT` again sends them. A late `PUT` that is
  ignored can get this answer too, for the entries of the stored scope.
- Send a `PUT` that failed again with the same number. The server may have stored
  the scope and failed before it told the scope's clients, and the repeat makes
  up for that, also when a newer `PUT` was stored in between: the repeat is
  ignored then, and the clients are told of the newer scope. Give each new version
  a new number: a repeat costs a fetch, and makes the scope's clients load their
  data again.
- The number decides which scope is stored, not the order of the data updates.
  When two `PUT`s with different data entries come at the same moment, connected
  clients can get the entries of the older one last, and keep that data until
  they connect again. The newer `PUT`, sent again with its number, sends them its
  entries again.
- Send the number with every `PUT` of a scope. A `PUT` without one is not
  compared: it replaces the stored scope, however new that is. One that replaces
  a scope without a number, at the same moment as the scope's first `PUT` with
  one, can also drop that number.
- `DELETE /scopes/<scope_id>` removes the number with the scope. So to go back
  from a number that was set too high, delete the scope and `PUT` it again. It
  also means that a `PUT` that arrives after the `DELETE` creates the scope
  again, whatever its number.
- `GET /scopes` and `GET /scopes/<scope_id>` show the number of a scope that has
  one. A scope without one is stored and shown as before.
- The server itself stores the `default` scope of
  [`OPAL_POLICY_REPO_URL`](/getting-started/configuration#opal_policy_repo_url),
  without a number, each time a leader starts.
- A server of an earlier release takes a `PUT` with a `revision` and stores the
  scope without it. While one still runs beside the new ones, as in a rolling
  upgrade, a `PUT` that it gets is not compared, and drops the number the scope
  had. Nothing else changes for it, but count on the number only once every
  server runs 0.10.2, and send each scope once more then.

### Changing which files a scope serves {#scope-filters}

`directories`, `extensions`, `manifest` and `bundle_ignore` choose the files of
the branch that a scope's clients get, and in which order. Since 0.10.2 a
`PUT /scopes` that changes one of them reaches the connected clients at once,
with no new commit: they are told to fetch their policy, and get the whole of it,
with the files the change lets in and without those it leaves out. Before, a
client that had the branch's last commit was told nothing, and got only the
differences between commits from then on, also when it connected again.

- The server can't tell which files a client got, only the commit it got them
  from. So it stores the time of the change, and from then on sends a client the
  whole policy instead of a difference until the client has a commit dated more
  than a day after the change. On a branch with few commits that means the whole
  policy at every reconnect, for weeks if no commit comes. It is more to send,
  and never a wrong policy.
- The day is for commits made on a computer whose clock is ahead. A client whose
  commit is dated more than a day ahead of its real time still gets a
  difference, without the change.
- What counts is what is chosen, not how it is written: another order, a
  repeated entry, or `policies/` for `policies` changes nothing. Neither does a
  `PUT` that changes only `auth` or `poll_updates`, or one that is ignored for
  its [`revision`](#scope-revision).
- `DELETE /scopes/<scope_id>` stores the time too, as the scope may be created
  again with other files.
- A server that starts with another `OPAL_POLICY_REPO_MANIFEST_PATH` changes the
  `manifest` of the scope `default`, and stores the time as well: a request for
  `/scopes/default/policy` with an older `base_hash` gets the whole policy.
  `opal-client` doesn't send that request: it reads the scope `default` whole, or
  asks `/policy`. While servers with the old and the new value start in turn, the
  one that started last decides.
- The times are in one Redis hash, `permit.io/ScopeFilterChanges`, by scope id. A
  `PUT` that can't store the time fails, and changes nothing. When a policy
  request can't read it, the client gets the whole policy, and the server logs
  one WARNING until it can read the times again. When Redis is emptied, the times
  are gone with the scopes: a client that was away during the change then gets a
  difference. A Redis user limited by an ACL needs this key, and the commands
  `HGET`, `HSCAN`, `HSET`, `HDEL` and `EVAL`.
- A server of an earlier release stores no time and always sends the difference.
  So change these settings once every server runs 0.10.2. To make up for a change
  made earlier, delete the scope and create it again.

### Moving a scope to another branch {#scope-moves}

A server keeps each branch as it fetched it last. So a scope that moves to a
branch it was on before, or that another scope was on, could find a server that
still has a commit of long ago, with rules that were removed since. Since 0.10.2
no client gets that commit while the server can fetch a newer one:

- A `PUT /scopes` that creates a scope, or changes the `url`, the `auth` or the
  `branch` of its source, stores the time.
- A server that has not fetched the branch since then, or in the minute before,
  asks for a fetch and holds the policy request until it is done: for up to 10
  seconds, or
  [`OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS`](/getting-started/configuration#opal_scopes_policy_fresh_fetch_wait_seconds)
  when that is longer. It does so whatever policy the client has, and with that
  setting at `0` as well. Once the branch is fetched, requests are answered at
  once again.
- A branch that the server doesn't have at all when the fetch fails or takes longer
  is a 503 with `Retry-After: 5`, never the policy of another branch. The scope's
  clients are told to fetch the policy once the branch is there.
- When the fetch fails or takes longer, or too many requests wait already
  ([`OPAL_SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT`](/getting-started/configuration#opal_scopes_policy_clone_wait_max_inflight)),
  the client gets the branch as the server has it, as before 0.10.2, and a WARNING
  names the scope: `Scope <scope_id> was moved to another repository or branch,
  and no fetch of its branch has succeeded on this server since`. For as long as
  a request would wait, those that follow a failed fetch are answered at once.
  Then the next one asks for a fetch again.
- The times are in one Redis hash, `permit.io/ScopeMoves`, by scope and a digest of
  the repository, the credentials and the branch. As with the
  [changes of the filters](#scope-filters), a `PUT` that can't store the time
  fails and changes nothing, a policy request that can't read it is answered as
  before 0.10.2, and a Redis user limited by an ACL needs the key and the same
  commands.
- A server of an earlier release stores no time when it takes the `PUT`, and does
  not wait.

### A scope's data sources

A client of a scope fetches the scope's `data.entries` from
`GET /scopes/<scope_id>/data` when it connects. Each entry is served with its
topics as `<scope_id>:data:<topic>`, the topics the client subscribes to (its
`OPAL_DATA_TOPICS`, each prefixed with its scope id); the client drops an
entry none of whose topics is one of those. A topic already written
`<scope_id>:data:<topic>` is served as it is, and the stored scope keeps its
topics as they were written.

A `PUT /scopes` that creates a scope with data entries, or changes a scope's
`data`, also publishes those entries, with the same topics, as a data update
to the scope's connected clients, as soon as it has stored the scope. So a
client that connected before its scope existed gets the scope's data without
reconnecting. The client fetches a pushed entry once: an entry's
`periodic_update_interval` polling starts at the client's next connect. A
`PUT` that leaves `data` as it was publishes no data update. Each entry goes
out whole, as `GET /scopes/<scope_id>/data` serves it.
A `PUT` without a [`revision`](#scope-revision) that fails before the data update
was published logs a WARNING: when the store kept the record anyway, a retry
finds the data stored and publishes nothing, and the scope's connected clients
get the new entries when they next connect. A retry with the same `revision`
publishes them.

While the worker that takes a `PUT /scopes` is in a
[gap of the broadcaster's backbone](/tutorials/trigger_data_updates#an-update-sent-while-the-broadcaster-is-disconnected),
it stores the scope and its data update reaches no client. Since 0.10.2 the worker
sends the entries of the stored scope once the gap is over, to the scope's clients
on every worker. It keeps in memory which scopes wait for that, at most 1,000: at
that many it logs a WARNING and takes no more, and a worker that restarts in the
gap forgets them. So a `PUT` with a `revision` answers 503 with `Retry-After: 5`
meanwhile: send the same `PUT` again until it is answered 201 or 200, and that
sends the entries too. One without a `revision` answers 201 and logs the same
WARNING, as its retry would publish nothing.

`POST /scopes/<scope_id>/data/update` publishes its entries with the same
topics, on those topics.

For a scope that is not stored, `GET /scopes/<scope_id>/data` answers an
empty configuration, or, when
[`OPAL_DATA_CONFIG_SOURCES`](/getting-started/configuration#opal_data_config_sources)
has an `external_source_url`, a redirect there, as `GET /data/config` answers,
with the request's bearer token as the `token` query parameter; a request
without one (possible with authentication off) is redirected to the URL as
configured. With
[`OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`](/getting-started/configuration#opal_data_config_external_source_fetch)`=true`
it answers the config the server fetches from there instead, with the token in
an `Authorization: Bearer` header (none for a request without one). With
[`OPAL_SCOPES_MISSING_SCOPE_DATA_NOT_FOUND`](/getting-started/configuration#opal_scopes_missing_scope_data_not_found)`=true`
it answers 404 instead, with no fetch or redirect: the server's own data
sources, and the client's token, then never reach a client of a scope that is
not stored. `OPAL_SCOPES_MISSING_SCOPE=not_found` answers 404 too (see
[A missing scope](#a-missing-scope)). With authentication on, a server whose
settings make it redirect such a client with its token logs a WARNING at start
that names these three settings.

### A missing scope

A scope is missing when its record is not in the scope store: it was never
stored, it was deleted, or the store lost it.
[`OPAL_SCOPES_MISSING_SCOPE`](/getting-started/configuration#opal_scopes_missing_scope)
says what the scope's clients get:

- `default` (the default): `GET /scopes/<scope_id>/policy` serves the policy of
  the scope named `default` (a 404 when that one is not stored either), and
  `GET /scopes/<scope_id>/data` an empty configuration, or the answer from the
  external source above (a 404 with `OPAL_SCOPES_MISSING_SCOPE_DATA_NOT_FOUND`
  on).
  A client whose scope is lost moves to the `default` scope's policy at its
  next policy fetch.
- `not_found`: both answer 404. An opal-client keeps the policy and data it
  has: after a policy 404 it reports itself unhealthy, and after a data 404 it
  keeps polling the entries of the scope's last data configuration that have a
  `periodic_update_interval`, until the scope is back or the client restarts.
  Its data connection then reconnects about every
  minute or two and asks again, each time a 404 (with a WARNING and a count),
  until the scope is back; a data update published between two of those
  connections is missed, and the next connect's fetch makes up for it. A client
  that starts while its scope is missing loads no policy until the scope is
  back. The client asks for the policy again too, with waits that grow up to 2
  minutes, so it also gets a scope back that no message told it of.

With authentication on, a token is answered this only for the scopes its
`allowed_scopes` claim lists (see [Tokens limited to some scopes](#tokens-limited-to-some-scopes)):
any other scope gets the 403 first, stored or not.

With either, every such request logs a WARNING
(`Requested scope <scope_id> not found, ...`) and counts
`opal_server.scopes.missing_scope`, tagged with the route (`policy` or
`data`). The metric does not say which scope, so that a store that loses many
scopes does not make a series for each: the WARNING names it, and so does the
webhook below.

To have the scope put back, set
[`OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL`](/getting-started/configuration#opal_scopes_missing_scope_webhook_url)
to an endpoint of whatever writes the scopes, and
[`OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_TOKEN`](/getting-started/configuration#opal_scopes_missing_scope_webhook_token)
to the token it expects. A worker that sees a missing scope POSTs

```json
{"scope_id": "internal", "route": "policy", "seen_at": "2026-11-11T09:30:00.000+00:00"}
```

with `Authorization: Bearer` and the token, at most once per scope per 5
minutes, in the background, with a 5-second timeout. It does not retry a POST
that did not get a 2xx answer, but posts the scope again at the first request
for it that comes 10 seconds or more after that POST began. With `not_found`,
or with `OPAL_SCOPES_MISSING_SCOPE_DATA_NOT_FOUND` on, a client of the scope
gets a 404 for its data and asks again by itself, as described above. With
neither, its data request is answered, and it may not ask again before it
reconnects or fetches its policy. An endpoint that will not store the scope
should answer 2xx too, or it gets the scope again at each such request. Each
POST is counted in `opal_server.scopes.missing_scope_webhook` by outcome. Of the
URL, the server logs only its scheme, host and port. A
`PUT /scopes` of the scope then stores it again and syncs it, and its clients
are told to fetch its policy and data.

`GET /scopes/ids` lists the id of every stored scope, sorted, from the names
of the store's keys, without reading the records as `GET /scopes` does. So a
writer can compare the scopes it expects with the stored ones cheaply. A scope
whose id is `ids` cannot be read with `GET /scopes/<scope_id>`; its other
routes are not affected. A `datasource` token with an `allowed_scopes` claim
gets the ids of its scopes only, as `GET /scopes` lists them.

### List the scopes with their commits {#scopes-summary}

`GET /scopes/summary` lists every stored scope in short, sorted by id, for a
writer that checks what is stored against what it wrote:

```json
{
  "scopes": [
    {
      "scope_id": "internal",
      "url": "https://github.com/company/policy",
      "branch": "main",
      "revision": 42,
      "commit": "6dcb09b5b57875f334f61aebed695e2e4193db5e"
    }
  ],
  "unreadable": [],
  "next": null
}
```

- `url` is the source's URL with any credentials in it masked. The answer holds
  no other credentials, and no data entries.
- `revision` is the scope's [revision](#scope-revision), left out when it has
  none.
- `commit` is the head of the scope's branch in the clone of the server that
  answers: what it makes the scope's bundles of. The server fetches nothing for
  the answer, so the git host can be ahead of it, and a branch deleted there
  can still have a commit here. `null` means that this server has no commit of
  the branch now: the clone is not there yet, or the branch is not in it. The
  scope's policy route and the server's log tell why. It is not by itself a
  reason to store the scope again.
- `unreadable` holds the ids of the scopes whose stored record this server
  cannot read, such as one encrypted with a key it does not have. The server
  logs an ERROR with the reason. A `PUT /scopes` of the scope replaces the
  record, and since 0.10.2 a `DELETE /scopes/<scope_id>` removes it.
- `next` is the last id the page looked at, or `null` on the last page.

An answer holds up to 1,000 scopes, or fewer with `limit`. Ask for the next page
with `after` set to `next`, until `next` is `null`:

```sh
curl -H "Authorization: Bearer $DATASOURCE_TOKEN" \
  "$OPAL_SERVER_URL/scopes/summary?limit=500&after=internal"
```

Go by `next`, not by the number of scopes: a page can hold fewer than `limit`
when a scope is deleted meanwhile or cannot be read.

- Each page reads the names of all the scopes' keys, and the records of its own
  scopes. That suits a check every few minutes, not one every second.
- A scope stored or deleted while you read the pages can be in them or not.
  Before you act on a scope that is not listed, ask for it with
  `GET /scopes/<scope_id>`.
- Each server answers for its own clones, and behind a load balancer each page
  can come from another server. To compare servers, ask each one directly.
- A server of an earlier release has no such route, and takes `summary` for a
  scope's id: it answers 404, or 403 to a token limited to some scopes. That
  does not mean that no scope is stored.

The route takes the tokens `GET /scopes` takes. A scope whose id is `summary`
cannot be read with `GET /scopes/<scope_id>`; its other routes are not affected.

### A scope's source URL

A scope's `policy.url` is the URL of a remote git repository:

- `https://` or `http://`, such as `https://github.com/company/policy`;
- `ssh://`, such as `ssh://git@github.com/company/policy.git`;
- `git://`;
- git's scp-like `[user@]host:path`, such as `git@github.com:company/policy.git`.

A `file://` URL or a path on the server's disk is a local source, which
`PUT /scopes` refuses with 422 unless the server sets
[`OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES`](/getting-started/configuration#opal_scopes_git_allow_local_sources)`=true`.
Turn that on only where whoever can write scopes may read every repository the
server can read, such as a development setup. The server tells a path from
scp-like syntax as git does: a URL with no scheme and no colon, or with a slash
before its first colon (`/srv/policy.git`, `./policy`, `./a:b`), is a path, and
any other URL with no scheme is scp-like (on Linux and macOS, `C:/policy` is
host `C`, not a drive). Whatever the settings, `PUT /scopes` also refuses a URL
git would not fetch from a remote: another scheme, a remote helper's
`transport::address`, no host, or a host or user starting with `-` (as any
of the parsers involved reads it, percent-decoded or not), which ssh would
take for an option; and an `ssh://` or `git://` URL whose host git reads
differently from the server, as it can when the user name holds a `/` or `[`
once percent-decoded, a `?` or `#` comes before the path or an `@[` after the
host, the host holds a percent-encoded character, or a host in brackets is not
an IP address: git would connect to the host it reads, not the one the server
checks. It refuses a host that holds a comma, whitespace or one of `*`, `?`,
`!`, `[`, `]` (an IPv6 address's brackets aside), `|` and `#` too:
ssh's known_hosts reads such a host as a list of hosts or a pattern, and the
host keys recorded for it would be taken for other hosts' keys. Such a host
is refused before each clone and fetch of a stored scope as well.

Whatever the settings, `PUT /scopes` also refuses, with 422 and the reason, a
source that every clone and fetch would refuse before git runs:

- an scp-like URL with a password (`user:password@host:path`): use an SSH key;
- a URL with a credential in its query string, fragment or a path parameter
  (`?private_token=...`, `#access_token=...`, `;private_token=...`): give it
  in the scope's `auth` instead;
- a URL that is not `http(s)` whose user holds its password
  (`ssh://pw:pw@host/repo.git`): remove the password, which git does not use
  there;
- a user, password or token with a newline or a NUL, in the URL or in `auth`;
- an SSH URL whose host the server cannot tell: write it as
  `ssh://[user@]host[:port]/path` or `[user@]host:path`.

The reply never repeats the URL. A scope stored with such a source by an
earlier release is still read: each of its syncs logs a WARNING with the same
reason and counts `source_refused`, until a `PUT` fixes it.

A remote source on the server itself or its link is refused with 422 too,
unless the server sets
[`OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES`](/getting-started/configuration#opal_scopes_git_allow_local_addresses)`=true`:
a loopback address (`127.0.0.0/8`, `::1`), a link-local one
(`169.254.0.0/16`, the cloud metadata address `169.254.169.254` among them,
`fe80::/10`), an unspecified one (`0.0.0.0/8`, `::`), a cloud metadata
address outside those (`100.100.100.200`, `fd00:ec2::254`, `fd20:ce::254`,
`fd00:c1::a9fe:a9fe`), Azure's platform address (`168.63.129.16`), or the
name `localhost`, its subdomains, `ip6-localhost` or `ip6-loopback`. An IPv4
address counts in every form a resolver takes (`127.1`, `2130706433`,
`0x7f000001`), and in an IPv6 address that carries it (IPv4-mapped, NAT64's
`64:ff9b::/96`, 6to4).

A remote source on a private network address is refused the same way, unless the
server sets
[`OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES`](/getting-started/configuration#opal_scopes_git_allow_private_addresses)`=true`
or lists its host in the list below: one in `10.0.0.0/8`, `172.16.0.0/12`,
`192.168.0.0/16` or `100.64.0.0/10`. So is any other address that the internet
does not route (`192.0.0.0/24`, `192.0.2.0/24`, `192.88.99.0/24`,
`198.18.0.0/15`, `198.51.100.0/24`, `203.0.113.0/24`, the multicast
`224.0.0.0/4`, the reserved `240.0.0.0/4`, and of IPv6 `2001::/23`,
`2001:db8::/32`, `3fff::/20` and every address outside `2000::/3`, such as those
in `fc00::/7`, `fec0::/10` and `64:ff9b:1::/48`), and any other address of the
server's own. Docker and
Kubernetes networks mostly give containers and services such addresses, so a git
server in the same Compose project or cluster needs one of the two settings.
The first sync pass of a start logs one ERROR with how many stored scopes are
refused for this.

`PUT /scopes` resolves no name; before each clone and fetch the server resolves
the source's host name once, within
[`OPAL_SCOPES_GIT_FETCH_TIMEOUT`](/getting-started/configuration#opal_scopes_git_fetch_timeout),
and refuses one that resolves to an address refused above then, alone or among
others, or to none. The policy route looks no name up either: it answers 503 for
a scope whose URL holds a refused address, while a scope refused for what its
host name resolves to, or for a redirect, is still served from the clone it has,
without updates, and each refusal is logged and counted (reason
`source_refused`). git then connects to the addresses checked, so a name whose
DNS changes in between is not followed: an `http(s)` source through `http.curloptResolve` (git 2.37 or
later; an older git resolves the name again, and the server logs a WARNING
saying so), an `ssh` source through ssh's `HostName`, its host key still
checked under its name, and a `git://` source through the address in the URL
git is given. With the list below empty, the server follows an `http(s)`
source's redirects itself before git runs, at most 5, each checked as a stored
source's URL is (a fresh lookup included); a redirect to such an address fails
the op, and git otherwise fetches from where the redirects led, following none.
Keep the server's pod from these addresses with
an egress policy (a Kubernetes NetworkPolicy, say) to cover what this cannot.
The list below limits the names.

[`OPAL_SCOPES_GIT_ALLOWED_HOSTS`](/getting-started/configuration#opal_scopes_git_allowed_hosts)
limits the hosts a source may be on. Empty, the default, a source may be on
any host the server can reach but those above. With
`OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES=true` and no list, whoever can write a
scope can have the server connect to any host of its private networks, and each
worker of a scopes server logs a WARNING at start that says so. Set the list when
scope writers are not fully trusted, or to allow git servers on private
addresses by name: a listed host may be on one, though not on the server itself
or its link. With it set, `PUT /scopes` refuses with 422 a source on a host
that is not in it. A host matches an entry that is the same
name, case aside, or the same IP address; the port and the user are not looked
at. The host is the one git connects to: for
`git@github.com:company/policy.git`, `github.com`. While the list is set, a URL
whose host could be read two ways is refused: one with a percent sign, a
backslash, a second `@`, or a `?` or `#` before its path, or a host that is not
a plain name or IP address.

The list holds names, not addresses: the server resolves no name, so it does
not see where a listed name's DNS points. git can follow HTTP redirects to
another host. With the list set, git follows no redirect, so with it a URL that
its server redirects (the old URL of a renamed repository) fails: use the URL it
redirects to.

git gives the credentials of an `http(s)` source (a token, `auth_type`
`github_token`; a user and password, `userpass`; or a user or password in its
URL) only to the source's own host and port, after a redirect too.

The server checks a stored scope's URL again before each clone and fetch, so a
scope stored by an earlier release, or before a
setting changed, is not fetched from a refused URL. Its sync fails: the server
logs an ERROR that names the setting, counts reason `source_refused` in
`opal_server.scopes.git_op_failures`, and backs the source off. Its clone, when
it has one, is left as it is, but its policy is not served from it:
`GET /scopes/<scope_id>/policy` answers 503 (`Retry-After: 60`), and the server
logs an ERROR that names the setting: on each worker, at most once per scope
every 10 minutes, with the count of the requests refused since the line before
(clients poll the route). So does the default
scope's bundle, served for an unknown scope id, when the default scope's source
is refused. The check reads the URL alone, and resolves no name: a host name
whose DNS points at the server is refused at the next clone or fetch, not on
the request. A `PUT` of an accepted URL fixes the scope. A clone or fetch of
`OPAL_POLICY_REPO_URL` is not checked, nor is its policy refused, for any scope
that names it: the default scope, whose source it is in scopes mode, or another.

### Git credentials

A scope's `policy.auth` says how the server signs in to its repository:

| `auth_type` | Fields | URLs it applies to | What the server sends |
|---|---|---|---|
| `none` | | any | nothing beyond what the URL holds |
| `github_token` | `token` | `http://`, `https://` (refused on an SSH URL) | user `git`, the token as its password |
| `userpass` | `username`, `password` | `http://`, `https://` only | that user and password |
| `ssh` | `username`, `private_key`, `public_key` (optional) | `ssh://`, `git+ssh://`, `ssh+git://`, scp-like `[user@]host:path` | the key, for the URL's user, else for `username` |

- A user and password written in an `http(s)` URL
  (`https://user:password@host/repo.git`) take precedence over a token or a
  `userpass` auth. A token or a user and password go only to the URL's own
  host and port (after a redirect to `https` on that host too), never to
  another server a redirect points at. A clone's `.git/config` keeps the
  source's URL without its password, and an `http(s)` URL without its user
  either: the credentials reach git from the stored scope. A clone that holds
  them loses them at its next fetch, with its reflogs (`.git/logs`).
- For SSH, the URL's user wins: `ssh://git@host/repo.git` and
  `git@host:repo.git` connect as `git`, whatever `username` says;
  `ssh://host/repo.git` and `host:repo.git` connect as `username`. Such a
  `username` cannot start with `-` or hold `:`, `/`, `[`, whitespace or a
  control character, which ssh or git would read as something else: write the
  user in the URL instead.
- `PUT /scopes` refuses auth the source cannot use with 422:
  `{"error": "userpass auth needs an http(s) URL"}` for `userpass` on a URL
  that is not `http(s)`, `{"error": "github_token auth needs an http(s)
  URL"}` for `github_token` on an SSH URL (`ssh://`, `git+ssh://`,
  `ssh+git://` or scp-like), and `{"error": "the source's SSH username cannot
  be given to ssh as it is; name the user in the URL instead"}` for such a
  `username`. A scope stored that way by an earlier release fails each sync
  with the same reason (`source_refused`) until a `PUT` fixes it. A token on
  an SSH URL never connected: the server's ssh is given no token and no key
  of its own.
- An `ssh` auth on a URL that is not an SSH one is not refused, though its
  key is not used: git reaches an `http(s)`, `git://` or `file://` URL
  without ssh, so such a scope syncs a repository that needs no key, as
  before. `PUT /scopes` logs a WARNING that names the scope and says its SSH
  key is not used.
- Scopes whose sources have the same URL share one clone only when they
  have the same credentials (the same `auth_type`, user and token, password or private
  key), or none. A private key is compared as the key it parses to: the
  same key with or without a final newline, with CRLF line ends, or in PEM
  or OpenSSH form, is one key and one clone. A scope never reads, or fetches into, a clone another
  scope's credentials made: a scope stored with another scope's URL and
  other credentials, or none, gets a clone of its own, which only its own
  credentials can fetch. The fetch backoff is kept per clone too. A clone's
  directory name in `git_sources` is a hash of the URL and, when the source
  has credentials, of a hash of them (a password's stretched with PBKDF2; the
  credentials are never written out). [`OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS`](/getting-started/configuration#opal_scopes_git_clone_per_credentials)`=false`
  names every clone by its URL alone, and shares it whatever the credentials.
- Each clone holds `.git/opal-clone-id.json`, which names the clone and says
  how its directory's name was derived. With
  `OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS` on, a clone without it, or with one
  written while the setting was off, is neither served nor fetched into. The policy
  route answers 503 for it, as for a clone not made yet, and the next sync of
  its source removes it and clones the source again (a clone a git op of
  another process holds is left for a later sync).
- A scope whose credentials stop working (a token or key revoked, a password
  changed on the git host) is still served from its clone as its last fetch
  left it: each sync's fetch fails (counted in
  `opal_server.scopes.git_op_failures` with reason `git_error` and cause
  `key_rejected`, or `repo_not_found` from a host that answers so for a
  repository the credentials may not read; an ERROR the first time and once
  an hour, DEBUG between, until a fetch succeeds) and
  backs the source off, but
  `GET /scopes/<scope_id>/policy` keeps serving the policy the clone holds,
  without updates. Revoking the credentials stops new fetches, not what the
  server already has: delete the scope to stop serving its clone; a `PUT`
  with working credentials brings it up to date again.

### Encrypting the stored scopes

The server stores each scope in Redis
([`OPAL_REDIS_URL`](/getting-started/configuration#opal_redis_url)) as one
record, under the key `permit.io/Scope:<scope_id>`. The record holds the
scope's git credentials (its token, password or private key), a password
written in its source URL, and its data entries with their fetch headers. By
default it is the scope's JSON, as written: whoever can read the Redis, or a
copy of it such as a backup, reads them. `GET /scopes` and
`GET /scopes/<scope_id>` mask them either way.

With
[`OPAL_SCOPES_SECRETS_KEY`](/getting-started/configuration#opal_scopes_secrets_key)
set, each record is stored encrypted with AES-256-GCM and bound to its scope
id:

```json
{"v":1,"kid":"k1","nonce":"<base64>","ct":"<base64>"}
```

`kid` names the key that opens the record. A record copied under another
scope's key does not open, nor does one that was altered. The keys' names,
and so the scope ids, stay readable: `GET /scopes/ids` lists them without
opening a record. The scopes API, the clones and what clients get are the
same with a key or without.

The key keeps what the records hold from whoever reads the Redis. It does not
keep a scope from whoever can write the Redis: a record stored without a key
is still read, so such a writer can store a scope of their own. Keep the
Redis to the OPAL servers either way.

Without a key, a scopes server logs a WARNING at start, once: from the
pre-fork scope preload, or, in a server without one (one started with
`opal-server run`), from its scopes leader
(`OPAL_SCOPES_SECRETS_KEY is not set: each scope's record, ... is stored in Redis as written. ...`).

#### Making a key

```bash
echo "k1:$(openssl rand -base64 32)"
```

What comes before the colon is the key id: 1 to 64 letters, digits, dots,
underscores and dashes, starting with a letter or digit. Give each key an id
of its own, such as the month it was made: a record names its key by that
id. A key not written `<key id>:<base64 of 32 bytes>`, or a key id given
twice across `OPAL_SCOPES_SECRETS_KEY` and
[`OPAL_SCOPES_SECRETS_OLD_KEYS`](/getting-started/configuration#opal_scopes_secrets_old_keys),
stops the start with an error that names the setting, never the key.

Keep the key in a secret store, such as a Kubernetes Secret the server's
environment reads, not in an image, a values file, or beside the Redis or
its backups. Every server that uses the Redis needs the same key. A record
whose key is lost cannot be read by anyone: see
[A record that does not open](#a-record-that-does-not-open).

#### Turning it on

Every server that uses the Redis must run 0.10.0 or later first. An earlier
release cannot read an encrypted record: while one is stored, its sync
passes and `GET /scopes` fail.

With one server, set `OPAL_SCOPES_SECRETS_KEY` and restart it. Its start
encrypts every stored record and logs
`Rewrote <n> stored scope record(s) at start, sealed with key 'k1' (OPAL_SCOPES_SECRETS_KEY)`.

With more than one, turn it on in two rollouts, so that no server meets a
record it cannot open:

1. Add the key to `OPAL_SCOPES_SECRETS_OLD_KEYS` on every server, with
   `OPAL_SCOPES_SECRETS_KEY` still unset. Nothing is rewritten, and each
   server can now open a record encrypted with the key.
2. Move the key from `OPAL_SCOPES_SECRETS_OLD_KEYS` to
   `OPAL_SCOPES_SECRETS_KEY` (a key id may appear only once across both).
   The first server to start with it encrypts every stored record, and the
   servers still on step 1 read them. A record one of those writes
   meanwhile is stored as its JSON, and so is every record when one of them
   restarts on step 1's settings: once every server runs step 2's, restart
   one of them once more, and its start encrypts what is left.

A server of this release that has the key in neither setting cannot open a
record encrypted with it: skipping step 1 takes those scopes away from the
servers not yet restarted, until they are.

#### Rotating the key

1. Make a key with a new id (`k2`), and add it to
   `OPAL_SCOPES_SECRETS_OLD_KEYS` on every server, keeping
   `OPAL_SCOPES_SECRETS_KEY=k1:...`.
2. Swap them: `OPAL_SCOPES_SECRETS_KEY=k2:...` and
   `OPAL_SCOPES_SECRETS_OLD_KEYS=k1:...`. The first server to start with
   them encrypts every record with `k2`. The servers still on step 1 read
   both keys, and encrypt what they write with `k1` until they restart.
3. Once every server runs step 2's settings, restart one of them once more:
   its start encrypts with `k2` any record still encrypted with `k1`, and
   logs no `Rewrote` line when there is none. Then remove `k1` from
   `OPAL_SCOPES_SECRETS_OLD_KEYS` on every server. With
   [copies of policies in Redis](#policy-copies), first wait for
   `OPAL_SCOPES_REMOTE_CHECK_INTERVAL` to pass once: a copy is encrypted with
   `k2` when its repository is checked.

Removing `k1` while a record is still encrypted with it stops the start that
finds it (see below): put `k1` back for one more start. Rotating the key does
not change a copy of the Redis made before: when a key may have leaked, rotate
it, and change the git credentials and headers the scopes hold too.

#### Turning it off

With `OPAL_SCOPES_KEEP_LAST_POLICY` at `redis`, set that to `disk` or `off` first:
a server doesn't start with it without a key.

1. Unset `OPAL_SCOPES_SECRETS_KEY` and put its key in
   `OPAL_SCOPES_SECRETS_OLD_KEYS` on every server. The first server to start
   rewrites every record as its JSON and logs
   `Rewrote <n> stored scope record(s) at start, as their JSON: OPAL_SCOPES_SECRETS_KEY is not set`.
   The servers still on the earlier settings read those records, and encrypt
   what they write until they restart.
2. Once every server runs these settings, restart one of them once more: its
   start rewrites as JSON any record that a server still on the earlier
   settings encrypted meanwhile, and logs no `Rewrote` line when there is
   none. Then remove the key from `OPAL_SCOPES_SECRETS_OLD_KEYS`.

Turn it off this way before you move any server to an earlier release.

#### A record that does not open

Each start reads every stored record, to rewrite those that are not in the
form the settings ask for.

- A record encrypted with a key id that neither `OPAL_SCOPES_SECRETS_KEY`
  nor `OPAL_SCOPES_SECRETS_OLD_KEYS` gives stops the start in the pre-fork
  scope preload (the images run it in gunicorn's master), before anything is
  rewritten, cloned or served:

  ```
  Cannot start: 2 stored scope record(s) are sealed with keys that neither OPAL_SCOPES_SECRETS_KEY nor OPAL_SCOPES_SECRETS_OLD_KEYS gives (key 'k0': 'external', 'internal'). Give each of those keys in OPAL_SCOPES_SECRETS_OLD_KEYS, or delete those scopes.
  ```

  It names up to five scopes per key, and counts the rest. Give the key in
  `OPAL_SCOPES_SECRETS_OLD_KEYS`. When the key is lost, delete those
  records (`redis-cli DEL 'permit.io/Scope:internal'`), start the server,
  and store the scopes again with `PUT /scopes`. A server without the
  preload logs the same text at ERROR from its scopes leader, and serves
  the other scopes.
- A record that does not open with the key it names (other key bytes were
  given that key id, the record was altered, or it was copied from another
  scope's key) is logged at ERROR and left as stored; the start goes on.
- While a server runs, a scope whose record does not open is left out of
  each sync pass and of `GET /scopes`, with an ERROR that names the scope and
  the key id, never what the record holds. `GET /scopes/<scope_id>` and the
  scope's policy and data routes answer 500: the scope is not missing, so
  the `default` scope is not served in its place. A `PUT /scopes` of the
  scope overwrites the record, and since 0.10.2 a `DELETE /scopes/<scope_id>`
  removes it, with a WARNING. The scope's clone stays then, as only the record
  says which one it is, until the
  [orphan sweep](/getting-started/configuration#opal_scopes_orphan_sweep_interval)
  removes it. The sweep removes no clone while a record does not open, and the
  delete of another scope keeps that scope's clone, with a WARNING that names
  the record: it may be of a scope on that clone.

### SSH host keys

An SSH source's host key is trusted on first use: the first fetch or clone
records it, and a later op refuses a different key. The fetch fails with
reason `host_key` in `opal_server.scopes.git_op_failures`, the source is
backed off, and the server logs an ERROR that names the record. The server
keeps one record per host and port, for every clone of a source there, in
`OPAL_BASE_DIR`'s `git_sources` directory (`.host-<hash of the host's
name>.known_hosts`, named in the log line that records it), with the key of
the type ssh negotiated.

A host the server user's `~/.ssh/known_hosts` names (the server's image lists
GitHub's keys there) must have a key that file lists instead, and is not
recorded; the file is read when it can be, as it is
before each op, and never written, so a key changed there applies at the next
op. Its hashed names, patterns (`*`, `?`, `!`) and `@revoked` keys count as
ssh reads them. A refusal for such a host names that file.

A clone made again keeps its record, and so does a new clone of a source on
the host, such as the one a changed token or key makes. When a host the
server user's `~/.ssh/known_hosts` does not name does change its key, delete
its record on each server, then refresh
the scope (`POST /scopes/<scope_id>/refresh`, or a `PUT` of the scope): the
source stays backed off until then, and that fetch records the new key. On
Kubernetes with the clones on an `emptyDir`, a new pod starts with no record,
so a rollout records every host again.

[`OPAL_SCOPES_GIT_SSH_KNOWN_HOSTS`](/getting-started/configuration#opal_scopes_git_ssh_known_hosts)
replaces trust on first use: only the hosts and keys in that file are
accepted, and nothing is recorded.

### Clones no scope uses

A clone stops being used when its scopes are deleted while the purge
broadcast is lost or the scope store cannot be read, when a scope's source
moves to another URL or credentials (a changed token, password or key makes a new clone), and at the
upgrade to OPAL 0.10.0, whose clones of sources with credentials are named
anew and which keeps one clone per repository (see
[Upgrading from 0.9.x or a 0.10.0 release candidate](#upgrading-from-0100)). Every
[`OPAL_SCOPES_ORPHAN_SWEEP_INTERVAL`](/getting-started/configuration#opal_scopes_orphan_sweep_interval)
seconds (600 by default; 0 turns it off), the scopes leader looks for the
clones in `git_sources` that no stored scope uses, and removes each one that
two looks that far apart found unused, at most 16 a look. Right
before it removes one it reads the scope store again, under the clone's lock,
and keeps the clone if a scope stored since uses it, or if a branch of the
clone names a stored scope that uses it; it keeps one a sync, a repack or
another git op holds for a later look. It removes nothing while the store
lists no scope, or while more than
[`OPAL_SCOPES_ORPHAN_SWEEP_MAX_SHARE`](/getting-started/configuration#opal_scopes_orphan_sweep_max_share)
of the clones (half, by default) are unused: a store that lost its scopes, or
a server pointed at another store, looks like that. Each look logs one INFO
line, counts `opal_server.scopes.orphan_sweep` by outcome and sets
`opal_server.scopes.orphan_clone_dirs` to the clones it found unused; each
removal counts `opal_server.scopes.orphan_clone_removed`.

- Only real directories named like a clone count: never a symlink (a WARNING
  names one, once), the leader's heartbeat file or anything else in
  `OPAL_BASE_DIR`. The clones readiness waits for always stay: of each URL in
  `OPAL_SCOPES_READY_REQUIRED_REPOS`, those its stored scopes use and, while no
  stored scope uses it, the clone a source without credentials on it uses.
  They count on neither side of the share.
- Each look reads the scope ids the store's keys list (as `GET /scopes/ids`
  lists them) and the records: a scope listed by key that reads back although
  the listing of the records missed it makes the look decide nothing
  (`store_inconsistent`). A scope whose record Redis evicted counts as
  deleted: its clone goes, and is cloned again once the record is back. Scope
  records have no expiry, so only an `allkeys-*` `maxmemory-policy` can evict
  them; check the scope store's policy.
- After a refusal a clone goes only once two looks in a row found the store
  no bigger, so a store being refilled keeps the clones of the scopes still to
  come. When the scopes really are gone, raise the share to 1 (no guard) for
  one restart.
- A clone goes only under its own lock and the repack lock, taken without
  waiting; with it go its lock file, its hung-op markers and the directories
  a clone of it was being made in. The SSH host key
  recorded for its host stays: every clone of that host shares it (see
  [SSH host keys](#ssh-host-keys)). One that cannot be removed counts
  `opal_server.scopes.orphan_clone_remove_failed` and is tried again one
  interval later, then two, four and so on, up to 64 intervals.
- In the clones it keeps, each look also removes the fetch marks
  (`.git/opal-fetched`), of success and of failure, of branches no stored
  scope of the clone tracks, and the temp files a mark writer that died left.
- Each look that could read the store also removes the week-old times that no
  stored scope needs: of [changes of the filters](#scope-filters) of a scope that
  is gone, and of [moves](#scope-moves) to a branch the scope is no longer on.
  With the sweep off they stay, about a hundred bytes for each.
- Each look, whatever the store says, also removes the lock files
  (`.<clone>.lock`) of clones that are no longer there, each under its lock
  taken without waiting: one a git op holds stays for a later look. A scope's
  delete removes its clone's lock file with the clone, and the one a delete of
  a scope never cloned makes.

What a look saw lives in the leader's memory: a restart or a new leader starts
over, which delays a removal and never hastens one.

### Tokens limited to some scopes

With authentication on, a token can carry an `allowed_scopes` claim: a list of
scope ids. `GET /scopes/<scope_id>/policy` and `GET /scopes/<scope_id>/data`
serve a token only the scopes its claim lists, and refuse a token without the
claim, and a `listener` token, which is for opal-client's own API. Clients poll
these two routes, so the server logs their refusals at DEBUG.

The routes that manage scopes hold a `datasource` token that carries the
claim to the same list:

- `PUT /scopes` (for the `scope_id` in its body), `GET /scopes/<scope_id>`,
  `DELETE /scopes/<scope_id>`, `POST /scopes/<scope_id>/refresh` and
  `POST /scopes/<scope_id>/data/update` answer 403 for a scope the claim does
  not list, stored or not, before they read or change anything. The server
  logs a WARNING that names the scope.
- `POST /scopes/<scope_id>/data/update` publishes on `<scope_id>:data:<topic>`
  for each of the update's topics. It also answers 403 when such a topic
  belongs to another scope too, one the claim does not list: a topic that
  holds `:data:` or `:policy:` itself, such as `other:data:policy_data`.
  `PUT /scopes` answers 403 for a data entry with such a topic, and stores
  nothing.
- `GET /scopes` and `GET /scopes/summary` list only the stored scopes the claim
  lists, and `GET /scopes/ids` only their ids.
- `POST /scopes/refresh` answers 403, since it syncs every scope. Refresh each
  of the token's scopes with `POST /scopes/<scope_id>/refresh`.
- `POST /data/config` publishes the token's update only when every topic of
  every entry is one of its scopes' topics (`<scope_id>:data:...` or
  `<scope_id>:policy:...`), and otherwise answers 403 before it publishes
  anything; the server logs a WARNING that names the topics. Publish a scope's
  data update with `POST /scopes/<scope_id>/data/update`, which adds the
  scope's prefix to each topic.
- On `/ws` the token may publish only on its scopes' topics and on
  `OPAL_STATISTICS_ADD_CLIENT_CHANNEL`: not on `webhook`, which asks the server
  to sync scopes, nor on a topic that belongs to no scope. Its publishes may hold at most
  [`OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES`](/getting-started/configuration#opal_pubsub_client_max_publish_bytes)
  of data, as any such token's. It may not subscribe to the topics
  opal-server uses itself either (see
  [Launch OPAL Client with a scope](#launch-opal-client-with-a-scope)).
- `GET /pubsub_client_info`, `GET /statistics`, `GET /stats` and
  `GET /internal/git-fetcher-cache-stats`, which show every scope's clients or
  the server's own state, answer the token 401, as they answer any token that
  is not a `datasource` token. So do `PUT` and `DELETE` of
  `/scopes/<scope_id>/token-cutoff`, also for a scope the claim lists (see
  [Ending a scope's older tokens](#ending-a-scopes-older-tokens)).

Scope ids are compared whole: a claim that lists `acme` does not allow
`acme:prod`. A claim that is not a list is refused with 403 on every scope
route. A token without the claim may manage every scope, and with
authentication off (`OPAL_AUTH_DISABLED=true`, no `OPAL_AUTH_PUBLIC_KEY`) no
route reads the claim.

### Ending a scope's older tokens

`PUT /scopes/<scope_id>/token-cutoff` makes the server refuse every token that
names the scope in its `allowed_scopes` claim and was issued before a time you
give, and close the `/ws` connections opened with one. No key changes, no other
scope's tokens are affected, and no server restarts:

```bash
curl --request PUT 'https://opal.yourdomain.com/scopes/internal/token-cutoff' \
  --header 'Authorization: Bearer <datasource token>' \
  --header 'Content-Type: application/json' \
  --data-raw '{"issued_before": 1798600000}'
```

`issued_before` is in whole seconds since the epoch, as a token's `iat` claim
is. A token whose `iat` is lower, or that has none, gets 401 on every route and
403 at the `/ws` handshake; one issued at that very second is accepted. Of a
token that lists several scopes, the cutoff of any of them counts. A token
without `allowed_scopes` is not affected.

The cutoff counts for every type of token that names the scope: `client`,
`listener` and `datasource`. A service that writes the scope with a `datasource`
token limited to it is refused too, on every route, until it has a newer token.
Issue such a service a new token as well before you set the cutoff, and use the
lowest `iat` of the tokens that must go on working.

Set it in this order, so that the new token is never refused:

1. Issue the scope's new token with `POST /token`, and store it where its
   clients read it.
2. Read back the token that is stored now, and take the `iat` from its claims.
   Do not take the time of day, nor the `iat` of the token you think you
   stored: when a write failed, or something else stored a token since, a
   cutoff later than the stored token's `iat` locks the scope's clients out.
3. Give the clients the stored token.
4. `PUT` the cutoff, with the `iat` of the stored token as `issued_before`.

When an older token leaked, do step 4 before step 3: the clients are then
refused until they have the new token.

A refused `/ws` handshake gets its 403 after 5 seconds. Some clients, such as
opal-client 0.9, connect again as soon as they are refused, and so ask only
once in that time.

- Both this route and `DELETE /scopes/<scope_id>/token-cutoff` take only a
  `datasource` token without `allowed_scopes`, and answer any other 401. The
  scope does not have to be stored.
- The answer, 200, gives the cutoff that is stored now: a later one that was
  stored stays, so the same request can be sent again. To move a cutoff back,
  `DELETE` it (204, also when there is none), and then `PUT` the earlier one.
  Without a cutoff, the older tokens are accepted again until they expire.
- A value that is not a whole number of seconds above 0, or is more than 60
  seconds ahead of the server's clock (one in milliseconds, say), answers 422
  and stores nothing.
- The worker that answers applies the cutoff before it answers. The server's
  other workers, and every other server on the same Redis, apply it within
  about 10 seconds, with or without a broadcaster. A server whose clock is more
  than 60 seconds behind the cutoff logs an ERROR and applies it once its clock
  gets there. Until then it keeps the scope's earlier cutoff, if it had read one.
- Each worker that applies it then closes its open `/ws` connections whose token
  the cutoff refuses, with code 1008 and the reason `token cutoff`, up to 0.2
  seconds apart. The client connects again, which needs a token the cutoff
  accepts.
- The cutoff stays when the scope is deleted, or stored again with
  `PUT /scopes`. The cutoffs are stored in a Redis hash of their own,
  `permit.io/ScopeTokenCutoffs`, and are no part of a scope's record. A Redis
  user limited by an ACL needs this key, and the commands `HGET`, `HSCAN`,
  `HSET`, `HDEL` and `EVAL`.
- Every server on that Redis must run 0.10.2 or later: an earlier one answers
  the two routes 404, and goes on accepting the older tokens.
- opal-client's own API does not know the cutoffs. To end a `listener` token it
  takes, list the token in
  [`OPAL_AUTH_REVOKED_TOKEN_IDS`](/getting-started/configuration#opal_auth_revoked_token_ids)
  on the client.

A refused token counts `opal_server.auth.verified` with `result:before_cutoff`
(see [Token verification metric](/tutorials/monitoring_opal#token-verification-metric)),
and the server logs `Refused a token of scope <scope_id>` at INFO, at most once
a minute for each scope. Each connection it closes logs
`Closed a /ws connection from <address>` at INFO.

While a worker cannot read Redis, the cutoffs it read before stay in force. It
logs one WARNING (`Could not read the token cutoffs of the scopes from Redis`)
and counts `opal_server.scopes.token_cutoff_read_errors`. A worker that starts
reads the cutoffs before it takes its first request, and waits up to 5 seconds
for them. When it cannot read them, it logs the same WARNING, serves without
them, and accepts the older tokens until a read succeeds, which it tries every
second. That read closes the connections opened with them meanwhile.

A Redis that loses its data loses the cutoffs with the scopes. A running worker
keeps those it read, and logs an ERROR
(`Redis lost the token cutoffs of the scopes`), until a cutoff is set or removed:
from then on, only the cutoffs stored since the loss count. A worker that starts
after the loss has none. So whatever stores the scopes again must also `PUT`
each cutoff again.

### Launch OPAL Client with a scope

```bash
docker run -it \
  --env OPAL_CLIENT_TOKEN \
  --env OPAL_AUTH_PUBLIC_KEY \
  --env OPAL_SERVER_URL \
  --env OPAL_DATA_TOPICS \
  --env OPAL_SCOPE_ID=internal \
  --env 'OPAL_INLINE_OPA_CONFIG={"addr": "0.0.0.0:8181"}' \
  -p 7766:7000 \
  -p 8181:8181 \
  permitio/opal-client
```

OPA listens on `127.0.0.1` by default; `OPAL_INLINE_OPA_CONFIG` makes it listen on every interface
so that `-p 8181:8181` reaches it. OPA checks no caller unless its token check is on, so it then
answers anyone who reaches the port (see
[who can reach the inline OPA](/getting-started/running-opal/run-opal-client/opa-runner-parameters#who-can-reach-the-inline-opa)).

With authentication on, a scoped client's token names the scopes it may read
in its `allowed_scopes` claim (a list of scope ids), which
`GET /scopes/<scope_id>/policy` and `GET /scopes/<scope_id>/data` check. The
same claim limits the client's pub/sub connection (`/ws`): it may subscribe
only to those scopes' policy and data topics
(`<scope_id>:policy:...` and `<scope_id>:data:...`), and a call that names
another scope's topic is refused whole, with a warning in the server's log that
names the topics. On a server with scopes (`OPAL_SCOPES=true`), unless it is a
`datasource` token, a token with no `allowed_scopes` claim may not subscribe to
any scope's topics, as it may not fetch any scope's policy or data either; such
a subscribe is refused the same way, and the server closes the connection.
There a topic shaped `<id>:data:...` or `<id>:policy:...` is a scope's topic,
also for a client that uses no scope, so keep such names out of the
`OPAL_DATA_TOPICS` of unscoped clients. A server without scopes serves no scope
and does not check this, so a topic such as `tenant:data:users` works there as
in OPAL 0.9.

A token with an `allowed_scopes` claim may not get the server-wide policy and
data either: it may not subscribe to topics that belong to no scope (such as
`policy_data` and `policy:.`), where the server publishes them, and
`GET /data/config` (the `OPAL_DATA_CONFIG_SOURCES` entries, fetcher headers
included, or their external source's config) and `GET /policy` (the
bundle of the server's own policy repo, `OPAL_POLICY_REPO_URL`) answer it 403.
A subscribe that names such a topic is refused whole: the server logs a warning
that names the topics and closes the connection. A scoped client never does
any of these: it prefixes every topic it subscribes to with its scope id, and
gets its bundle from `GET /scopes/<scope_id>/policy` and its data config from
`GET /scopes/<scope_id>/data`. Tokens without the claim may subscribe to topics
that belong to no scope.

Publishing on `/ws` also depends on the token's `peer_type`. A `datasource`
token without an `allowed_scopes` claim may publish on any topic, as it may
call `POST /data/config`. One with the claim may publish on its own scopes'
topics and on `OPAL_STATISTICS_ADD_CLIENT_CHANNEL`, where an opal-client
reports its connection. Any other token, such as a `client` token, may publish
only on `OPAL_STATISTICS_ADD_CLIENT_CHANNEL`. The server refuses any other
publish whole: it logs a warning that names the topics and closes the
connection.

A scoped client may publish updates through its own connection on its own
scopes' topics whatever its `peer_type`, as a policy decision point that
forwards local data updates to the other clients of its scope does, and on no
other scope's. Where clients only listen, set
[`OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE`](/getting-started/configuration#opal_ws_client_publish_in_own_scope)
to `false` on the server: the warning and the reason the connection closes with
then name the setting, and updates are published with a `datasource` token, on
`POST /scopes/<scope_id>/data/update`.

Only a `datasource` token without an `allowed_scopes` claim may subscribe to
the topics opal-server uses itself:
`webhook` (the git webhook trigger and scope refreshes),
`OPAL_BROADCAST_KEEPALIVE_TOPIC`, and the statistics channels
`OPAL_STATISTICS_WAKEUP_CHANNEL`, `OPAL_STATISTICS_STATE_SYNC_CHANNEL`,
`OPAL_STATISTICS_SERVER_KEEPALIVE_CHANNEL`,
`OPAL_STATISTICS_ADD_CLIENT_CHANNEL` and `OPAL_STATISTICS_REMOVE_CLIENT_CHANNEL`.
The server refuses any other token's subscribe that names one of them the same
way. opal-client publishes its statistics on
`OPAL_STATISTICS_ADD_CLIENT_CHANNEL` but never subscribes to these topics.

A refusal's warning names at most the first 10 of the topics it refuses, and
how many there are, and cuts a topic longer than 100 characters to its first
100. With authentication off (`OPAL_AUTH_DISABLED=true`, no
`OPAL_AUTH_PUBLIC_KEY`), none of these limits apply, whatever
`OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE` is set to.

:::warning Breaking change in OPAL 0.10: client tokens publish on `/ws` only in their own scopes
A client token without an `allowed_scopes` claim can publish only its statistics
on `/ws`, and a token with the claim only on its own scopes' topics; a refused
publish closes the connection, with a warning in the server's log. Publish other
data updates with `POST /data/config` (or `POST /scopes/<scope_id>/data/update`)
and a `datasource` token. opal-client publishes only its statistics, so it needs
no change.
:::

:::warning Change in OPAL 0.10: `allowed_scopes` limits `datasource` tokens
A `datasource` token that carries an `allowed_scopes` claim manages only the
scopes it lists (see [Tokens limited to some scopes](#tokens-limited-to-some-scopes)):
the other scopes' routes answer 403, `GET /scopes` lists only its scopes, and
`POST /scopes/refresh` answers 403. `POST /data/config` answers it 403 for a
topic that is not one of its scopes' topics, and on `/ws` it may publish only
on its scopes' topics and `OPAL_STATISTICS_ADD_CLIENT_CHANNEL` (not on
`webhook`), with at most `OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES` of data. It
may not subscribe to the topics opal-server uses itself, and
`GET /pubsub_client_info`, `GET /statistics`, `GET /stats` and
`GET /internal/git-fetcher-cache-stats` answer it 401. An `allowed_scopes`
claim that is not a list is refused on every scope route, the policy and data
routes included, and on `POST /data/config`, and scope ids are compared whole.
Tokens without the claim are not affected.
:::

:::warning Change in OPAL 0.10: a scope's source must be a remote repository
A scope's source can no longer be a `file://` URL or a path on the server's
disk unless `OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES=true`: `PUT /scopes` refuses
it with 422, and a scope stored with one is neither cloned nor fetched (its
sync logs an ERROR and counts reason `source_refused`), nor is its policy
served from the clone an earlier release made of it (503). Nor can it be a URL git
would not fetch from a remote (another scheme, `transport::address`, no host,
a host that is a list of hosts or a pattern such as `a.example,github.com`),
whatever the settings. `OPAL_POLICY_REPO_URL` is not checked. See
[A scope's source URL](#a-scopes-source-url).
:::

:::warning Change in OPAL 0.10: SSH host keys are trusted on first use
A scope source's SSH host key is recorded on its first fetch or clone, and a
later op refuses a different key, or, for a host the
server user's `~/.ssh/known_hosts` names, a key that file does not list (see
[SSH host keys](#ssh-host-keys)). A host behind a load balancer whose nodes
have different keys fails on the nodes whose key was not recorded. In
scopes mode an `OPAL_SCOPES_GIT_SSH_KNOWN_HOSTS` file that cannot be read
stops the server. A server in scopes mode does not start when
`OPAL_BASE_DIR`'s `git_sources` path holds whitespace, `%`, `$`, a quote or a
backslash (without `OPAL_SCOPES_GIT_SSH_KNOWN_HOSTS`).
:::

:::warning Change in OPAL 0.10: a scope's data entries reach its clients
A scope's data entries are served and published with their topics as
`<scope_id>:data:<topic>` (see [A scope's data sources](#a-scopes-data-sources)):
- An entry whose topics were written otherwise, such as the default
  `policy_data`, was dropped by the scope's clients and now loads.
- `POST /scopes/<scope_id>/data/update` writes its entries' topics as
  `<scope_id>:data:<topic>`, which the scope's clients take, where earlier
  releases wrote `data:<topic>`, which they dropped; a topic already starting
  with `<scope_id>:data:` is kept as it is.
- A `PUT /scopes` that creates a scope with data entries or changes its `data`
  now makes the scope's connected clients fetch those entries.
- `GET /scopes/<scope_id>/data` for a scope that is not stored answers an
  empty configuration. With an `external_source_url` in
  `OPAL_DATA_CONFIG_SOURCES` it answers as `GET /data/config` does: by default
  a redirect there with the client's token in the URL, and with
  `OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH=true` the config the server fetches
  itself, with the token in an `Authorization: Bearer` header (see
  [A scope's data sources](#a-scopes-data-sources)).
:::

:::warning Change in OPAL 0.10: scope clones are kept per credentials
A scope source with credentials (`github_token`, `userpass` or `ssh`) is
cloned into a directory named by a hash of its URL and its credentials, where
earlier releases named it by the URL alone (see
[Git credentials](#git-credentials)). At upgrade such a source is cloned again
on its first sync, and its old clone directory in `git_sources` is no longer
used: it is gone with the pod when `OPAL_BASE_DIR` is on an `emptyDir`, and
otherwise the orphan sweep removes it (see
[Clones no scope uses](#clones-no-scope-uses)). A changed token, password or
key now makes a new clone as well: the scope's policy route answers 503 until
that clone is made, and the orphan sweep removes the old one. A source
without credentials keeps its
clone's directory name, but on a persistent `OPAL_BASE_DIR` it is cloned
again once too: an earlier release's clone holds no `.git/opal-clone-id.json`,
so it is not served (503) until its first sync has replaced it. A probe that checks a clone's last fetch by its directory should find
the clone by the remote URL in its `.git/config`, for example
`grep -l 'url = git@git.example.com:org/policy.git' git_sources/*/.git/config`,
or the deployment can set `OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS=false` until
it does (the server then logs a WARNING at start). A probe or script that names a clone directory by the hash of its URL
alone (`sha256(url)-<shard>`) finds the clone of a source with credentials no
longer.
:::

:::warning Change in OPAL 0.10: a scope's source may not be on the server or its link
`PUT /scopes` refuses a source on a loopback, link-local, unspecified or
cloud metadata address, or on `localhost`, with 422, and a scope stored with one is neither
cloned nor fetched (its sync logs an ERROR and counts reason
`source_refused`) nor served (503), unless `OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES=true`.
A source given by a host name that resolves to such an address is neither cloned
nor fetched, and the clone OPAL 0.10 made of it, if any, is served without updates.
`OPAL_POLICY_REPO_URL` is not checked at clone and fetch time. See
[A scope's source URL](#a-scopes-source-url).
:::

:::warning Change in OPAL 0.10: a scope's source may not be on a private network
`PUT /scopes` refuses a source on a private network address (`10.0.0.0/8`,
`172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7` and the others listed in
[A scope's source URL](#a-scopes-source-url)) with 422, and a stored scope whose
source is on one, by its URL, its host name's DNS or a redirect, is neither
cloned nor fetched (reason `source_refused`), unless
`OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES=true` or
`OPAL_SCOPES_GIT_ALLOWED_HOSTS` lists its host. With the address in its URL it
is not served either (503); a source refused for its name's DNS or a redirect
keeps the clone OPAL 0.10 made of it, if any, which is served without updates.
`OPAL_POLICY_REPO_URL` itself is not checked at clone and fetch time, for any
scope that names it. At start, one
ERROR says how many stored scopes are refused, those still served included.
:::

:::warning Change in OPAL 0.10: scope ids that name another scope's topics
`PUT /scopes` answers 422 for a `scope_id` that holds `:data:` or `:policy:`,
or ends in `:data` or `:policy` (see [Use a REST API call to create or change a scope](#use-a-rest-api-call-to-create-or-change-a-scope)).
The `Scope` model of `opal_common` refuses such an id as well. A scope stored
with such an id earlier is served as before.
:::

## How the server fetches scope repositories

The server clones and fetches each scope's repository with the git command
line, git 2.32 or later, run under `/bin/sh`, with `ssh` for SSH sources. The
official images have all three. Each repository has one clone, which every
scope on it shares. A clone gets
[`OPAL_SCOPES_GIT_CLONE_TIMEOUT`](/getting-started/configuration#opal_scopes_git_clone_timeout)
(by default 5 times `OPAL_SCOPES_GIT_FETCH_TIMEOUT`), and a fetch
[`OPAL_SCOPES_GIT_FETCH_TIMEOUT`](/getting-started/configuration#opal_scopes_git_fetch_timeout);
git is stopped at either. One that is not done within its first try, a share of
that timeout
([`OPAL_SCOPES_GIT_FIRST_TRY_SHARE`](/getting-started/configuration#opal_scopes_git_first_try_share),
a quarter by default), is stopped and starts over once on a new connection,
with the whole timeout: a connection to a git host that crawls stays slow until
it ends. The server checks for git and `/bin/sh` at start
only with `OPAL_SCOPES` on; a policy repository tracked outside scopes mode
(`OPAL_POLICY_SOURCE_TYPE=GIT`, the default) runs git too.

Each worker process runs up to
[`OPAL_SCOPES_GIT_MAX_WORKERS`](/getting-started/configuration#opal_scopes_git_max_workers)
clones and fetches at once (10 by default). Once it has had clones or
fetches of repositories on more than one host, one host's clones and fetches
take at most all but a tenth of those slots (9 of 10, 18 of 20), and its
others wait for one of them to end: a host that is slow or stops answering
leaves a slot for the scopes of the other hosts. A sync pass does the same
for the scopes it syncs. A worker whose repositories are all on one host, such
as one git provider, lets that host take every slot. The policy repository
(`OPAL_POLICY_REPO_URL`) counts for no host. A host whose clones and fetches
time out is limited further, by
[`OPAL_SCOPES_GIT_HOST_SHARE`](/getting-started/configuration#opal_scopes_git_host_share).

A fetch asks the remote only for the branches its syncs need, over git's
protocol v2, so the server lists and sends only those branches. A refresh of
a scope, a `PUT /scopes`, or a policy request for a branch the clone does not
have yet fetches that scope's branch; the syncs that wait while a clone is
being fetched share its next fetch. A sync pass (at start, after the
broadcast backbone reconnects, `POST /scopes/refresh`, the periodic one)
fetches every branch the stored scopes track, in one fetch per clone, or
every branch of the repository when they are more than
[`OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES`](/getting-started/configuration#opal_scopes_git_cli_narrow_fetch_max_branches)
(1,000 by default).

The scopes on one branch share what a fetch brings: when a fetch for one of
them moves the branch, the clients of all of them are told, those of the scope
that asked first. A commit on a branch that several scopes use therefore
reaches all their clients with the next fetch of that branch, whichever scope
it was for. A scope with a branch of its own doesn't wait for the scopes of a
branch that many share. Nor do the scopes with `poll_updates`: their periodic
pass runs beside a sync pass of every scope. While such a pass runs, it is the
one that tells the scopes of a branch that more than 8 of them use.

The periodic pass reads the records of the scopes with `poll_updates` from
Redis, not those of every scope. Each server learns of a scope that starts or
stops polling from the message a `PUT` or a `DELETE` sends to all of them. When
that message is lost, the server finds out from the first periodic pass that
starts 10 minutes or more after every record was last read: it reads them all
again, and tells the clients of the scopes whose source has changed. When that
read fails, for one because a record is not a scope, the server logs an ERROR,
polls the scopes it knows to poll, and tries again with the next periodic pass.

Each server has clones of its own, and fetches for itself. When a fetch for a
refresh or a policy request brings new commits, the server announces them to
the other servers before it tells its clients. A server whose clone doesn't
have the commit on that branch fetches it, and tells its clients too. So a
refresh that one server missed, or whose fetch failed there, reaches the
clients of that server all the same. When the git host doesn't give a server
the announced commit yet, or the commit that a refresh named, the server looks
for it again every 30 seconds, for 10 minutes or until the branch moves to
another commit.

A refresh whose fetch fails because the git host doesn't answer, or because its
name can't be looked up, is tried again until it works: after 5, 10, 20 and 40
seconds, then every minute. So are the clones that a sync pass of every scope
could not fetch. After 24 hours the source's
[failure backoff](/getting-started/configuration#opal_scopes_git_backoff_base_seconds)
sets the pace. With the [regular check](#remote-check) on, the server waits for
the check to get an answer from the repository, and then fetches at once. A
failure that somebody has to repair, such as a refused key or a repository that
is gone, isn't tried again before the next refresh or sync pass. The clients of
a scope that was moved to another branch meanwhile are told once a fetch of its
repository works again, whichever scope that fetch was for. A refresh that
comes while the server can't read the scope from Redis is made good at the same
pace, once Redis answers. That needs a scope the server knows from an earlier
read: one it never read is synced by its next refresh or sync pass.

A policy request with no `base_hash` (a client that holds
no policy yet) asks every server to fetch the scope's branch, at most once per
10 seconds for a branch, and is answered at once with what this server has. A newer
commit reaches the client with the notice that follows the fetch. On a branch with
thousands of scopes it takes a while until all of them are told, so every server first
tells the scopes whose clients were answered before the fetch was over. When more
than 100 scopes of a branch ask a server worker within a second, the others are told in
the usual order.

If a new client must not start on an older policy, not even until that notice comes, set
[`OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS`](/getting-started/configuration#opal_scopes_policy_fresh_fetch_wait_seconds)
above 0, for example to `10`. Its first policy request then waits up to that many seconds
for this server's fetch, so its first policy takes as long as the fetch does. A client
whose wait runs out, or whose fetch fails and is tried again, is told first too.

A request whose `base_hash` this server's clone has not reached always waits for that
fetch. Its client holds a newer commit, from a server whose clone was fetched later, and is
not sent an older bundle: once the fetch brings its commit it gets the diff
from it. When a fetch that started after a request with that `base_hash`
reached the server worker (this one, or one within the wait before it)
succeeded without it, the branch does not hold that commit (a force push took it off the branch, or it was never the repository's,
as for every client of a scope that a `PUT /scopes` has moved to another
repository), and the client gets the full bundle. Otherwise it gets a 503 with
Retry-After 5, and keeps the policy it has; a request that takes the fetch of
an earlier ask on that worker, one that started before its commit was pushed,
gets that 503 until the ask is older than the wait. Such a request waits for up to 10
seconds, or as long as the setting says when that is longer. The requests of a scope that
was just [created or moved](#scope-moves) wait for a fetch in the same way, whatever their
`base_hash`. A request for a branch that the server's clone lacks asks for a fetch too, and
waits for it only with the setting above 0. The answer is a 503 with Retry-After 5 until a
fetch has brought the branch, and a 409 once a fetch has shown that the repository has no
such branch.

A client asks for its policy a few times, and may then only wait for a notice. So a
server that refused a scope its policy with such a 503 or 409 tells the scope's
clients to fetch it as soon as it can serve it, also when it told them of the same
commit before. When its leader stops in between, the next one doesn't know of the
refusal, and the clients are told of the branch's next commit.

### Checking the repositories regularly {#remote-check}

A server fetches when something asks it to: a refresh, a policy request, a sync
pass. So it doesn't notice a commit that no refresh asked for. Nor does it
notice that a branch is gone from the repository: a fetch works as before, and
the clone keeps the branch.

With
[`OPAL_SCOPES_REMOTE_CHECK_INTERVAL`](/getting-started/configuration#opal_scopes_remote_check_interval)
set, each server's leader asks every repository for the list of its branches
once in that many seconds. This downloads no history. For the branches that
stored scopes name, it compares the list with the clone:

- **A branch has another commit.** The server fetches it, with all other such
  branches of the repository in one fetch, and tells the clients of its scopes.
  So with the check on, a server takes new commits by itself. Leave it off (the
  default) if your refreshes decide when a commit goes out.
- **A branch is gone from the repository.** A WARNING names it, and
  `opal_server.scopes.lost_branches` counts it. Its scopes are served from the
  clone as before, unless
  [`OPAL_SCOPES_GIT_FETCH_PRUNE`](/getting-started/configuration#opal_scopes_git_fetch_prune)
  is on: then the next fetch removes the branch from the clone too. A new server
  has no clone, and can't get the branch from the repository until it is pushed
  again. The other servers can keep a copy of its policy for that case: see
  [Copies of lost branches' policies in Redis](#policy-copies).
- **Neither the repository nor the clone has the branch.** An ERROR says so, as
  after a fetch (`Did not find target branch on remote`).

Only a complete list says that a branch is gone, never a repository that doesn't
answer or refuses the server. A list that is empty, or lacks more than half of
the branches, is asked for again after 60 seconds before the server believes it.

The check also finds out when a repository works again. After a failed fetch it
asks at once, then every 30 seconds, and only one repository of a git host that
doesn't answer. A list that takes longer than 60 seconds counts as no answer.
Until there is one, the server doesn't try the failed fetch again, so a host
that hangs keeps one git process waiting and not two. A repository that refuses
the server, for example because its key was revoked, is asked less often each
time, up to an hour apart. When the repository answers again, the server fetches
what it missed at once, without a refresh. When a git host answers again, all of
its repositories are checked, first those of
[`OPAL_SCOPES_READY_REQUIRED_REPOS`](/getting-started/configuration#opal_scopes_ready_required_repos).

Every server checks every repository, so weigh the number of both against the
limits of your git host.

### Readiness and the first clones

By default `/healthcheck` does not look at the scope clones: a new server is
Ready before it has cloned anything, and a policy bundle request for a scope
whose clone has not landed yet cannot be served. To keep a new
server out of service until it can serve its main repositories, list them in
[`OPAL_SCOPES_READY_REQUIRED_REPOS`](/getting-started/configuration#opal_scopes_ready_required_repos),
comma-separated, each URL written exactly as the scopes' policy sources write
it:

```
OPAL_SCOPES_READY_REQUIRED_REPOS=git@github.com:example/policy.git
```

`/healthcheck` then answers `503` until one clone of each of them has landed
(scopes on one URL with different credentials have clones of their own, see
[`OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS`](/getting-started/configuration#opal_scopes_git_clone_per_credentials),
and any one of them will do), with how many clones it waits for (never which:
`/healthcheck` answers anyone, and the name of a clone of a source with
credentials is a hash of them). A worker stops waiting once one clone of each
required repository has landed, and never waits again. Each worker logs a
WARNING that names the clones it waits for, by their directories in
`git_sources`, once each. Write the URLs without `#`,
quotes or backslashes (percent-encode them): the list is read like a shell word
list, and a server in scopes mode refuses an entry it would change. A URL that no stored
scope's policy source uses is never cloned, so `/healthcheck` stays `503` until
a stored scope uses that URL; the server logs a WARNING naming it (masked) at
the preload and at the leader's sync passes. The clones a worker waits for
are those the stored scopes on a URL use, as its last sync pass (or the
pre-fork preload's) read them; for a URL that no scope it read uses, such as
one whose first scope was stored after the start, it waits for the clone in
`git_sources` whose remote is that URL, whichever worker made it. A landed
clone in `git_sources` whose remote is the URL counts too. Each worker
remembers the repositories one of whose clones it has seen landed, so a later
failed fetch, a remote that is down, a clone deleted and cloned again, or
another clone of the repository that has not landed (a scope stored with
other credentials, a rotated token) does not take a Ready server out of
service. Which clones the stored scopes use, a worker takes from the preload,
and the leader from each of its sync passes.
There is no grace period: allow for the first clones in the deployment's
rollout deadline (`progressDeadlineSeconds` on Kubernetes). Readiness never
restarts the server. `/healthz/started`, for a startup probe, waits for the
same clones, and for a heartbeat of the scopes leader; it answers `200`
from then on (see [health checks](/tutorials/monitoring_opal#health-checks)).

If the server can't fetch a required repository later on, it stays in service
with the policy that its clone has. `/healthcheck` still answers `200`, and its
body says that new policy may not arrive:

```json
{"status": "ok", "policy_updates": "degraded"}
```

The gauge `opal_server.scopes.policy_updates_degraded` is 1 for as long. When
this begins and ends is described in
[Degraded policy updates](/tutorials/monitoring_opal#degraded-policy-updates).

To move probes off scripts that read the clones' `FETCH_HEAD` files, point
the readiness probe at `/healthcheck` with this setting, the startup probe at
`/healthz/started` and the liveness probe at `/healthz/live`. They need no
clone directory names; readiness and startup wait while a required clone is
missing, and none of them fails when a fetch fails. A clone's fetch age moves from the liveness probe to the
`opal_server.scopes.repo_fetch_age_seconds` metric. With
[`OPAL_SCOPES_GIT_RECLONE_HUNG_ON_START`](/getting-started/configuration#opal_scopes_git_reclone_hung_on_start)
on, a start keeps a landed clone of a required repository that a hung git op
marked, where it deletes any other marked clone, so a restart does not wait
for a fresh clone.

### A restart while the git host is down {#start-from-disk}

By default a server that restarts fetches every scope clone before it starts
its workers. While the git host does not answer, each of those fetches runs
into its timeout, and the server is not Ready until they all have, although the
policies it served before are still on its disk. To have it serve those at
once, set
[`OPAL_SCOPES_KEEP_LAST_POLICY`](/getting-started/configuration#opal_scopes_keep_last_policy):

```
OPAL_SCOPES_KEEP_LAST_POLICY=disk
```

A server that finds at least one usable clone of a stored scope in
`OPAL_BASE_DIR` then fetches nothing before its workers start:

- It serves what each clone holds. That is the policy as of the clone's last
  fetch, so it can be older than the repository. The server logs `Starting from
  the scope clones on the disk`, with how long ago the clone that was fetched
  longest ago was fetched (a fetch of any of its branches counts), and a WARNING
  that names clones of which it cannot tell.
- It clones what is missing or damaged first. With
  `OPAL_SCOPES_READY_REQUIRED_REPOS` set it does so only for the repositories
  listed there, and the scopes leader clones the others once the workers run.
  Without a list, a missing clone on a host that does not answer holds the
  start for up to `OPAL_SCOPES_GIT_CLONE_TIMEOUT`. A damaged clone stays until
  its new clone is complete, so while its host does not answer, its scopes on
  the branches that the damage did not reach are served.
- The leader's first sync pass fetches every clone and tells the clients what
  changed. A clone whose host does not answer is tried again until that works,
  as after every sync pass of every scope.
- A client that got a newer commit than the clone's from another server keeps
  it: its policy bundle request gets a 503 until the clone was fetched, and not
  the older policy.
- A scope that the clone has no record of telling a commit, such as one stored
  while the server was down, is told of none until a fetch of its branch works.
- `OPAL_SCOPES_GIT_RECLONE_HUNG_ON_START` deletes nothing at such a start, and
  a WARNING says so.

Keep `OPAL_BASE_DIR` on storage that outlives the restart, and that no other
running server uses. A container that restarts in place keeps its disk; one that is
replaced starts with an empty one, unless a volume of its own is mounted there.

This does not help a server that has no clone yet. A new server, or one replaced
with an empty disk, clones everything before its workers start, with this
setting as without it. While the git host is down it has no policy to serve, so
don't replace all servers at once during an outage.

### Copies of lost branches' policies in Redis {#policy-copies}

When a branch is deleted from its repository, the servers whose clone has it
serve its scopes as before. A new server, or one replaced with an empty disk,
can't get the branch any more. With the value `redis`, the servers that have the
branch store a copy of its policy in Redis for those that don't:

```
OPAL_SCOPES_KEEP_LAST_POLICY=redis
OPAL_SCOPES_SECRETS_KEY=k1:<base64 of 32 random bytes>
OPAL_SCOPES_REMOTE_CHECK_INTERVAL=600
```

`redis` also does what `disk` does. A server in scopes mode starts with it only
if all of this holds, and otherwise names each setting to change:

- [`OPAL_SCOPES_SECRETS_KEY`](/getting-started/configuration#opal_scopes_secrets_key)
  is set. The copies are only stored encrypted, with the key of
  [the stored scopes](#encrypting-the-stored-scopes).
- [`OPAL_SCOPES_REMOTE_CHECK_INTERVAL`](/getting-started/configuration#opal_scopes_remote_check_interval)
  is above 0. Only [this check](#remote-check) finds a lost branch.
- [`OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS`](/getting-started/configuration#opal_scopes_git_clone_per_credentials)
  is on, and
  [`OPAL_SCOPES_GIT_FETCH_PRUNE`](/getting-started/configuration#opal_scopes_git_fetch_prune)
  is off. Both are the defaults.

How long there is a copy:

- It is stored when a complete list of the repository's branches lacks a branch
  that a stored scope names. A git host that doesn't answer, a refused key and a
  repository that isn't found never store, renew or remove a copy.
- It is removed when the repository has the branch again.
- Otherwise each check that finds the branch gone keeps it for 7 more days. When
  no scope names the branch any more, it ends within 7 days.
- A new server that misses a branch puts it on a list in Redis as it starts. One
  that starts from the clones on its disk does so when it first checks the
  repository. The other servers read that list every 10 seconds and check the
  repository at once. So the copy doesn't have to wait for their next regular
  check.

Scopes with the same repository, credentials, branch and filters share a copy.
When Redis fails or is slow, no copy is made and the server goes on without: no
start waits more than 10 seconds for the list. A full Redis can refuse to store a
copy: one WARNING says what Redis answered, and it is tried again at each check.

How a copy is served, by a server whose clone lacks the branch:

- `GET /scopes/<scope_id>/policy` answers with it at once, with the whole policy,
  if the client holds no policy yet or the commit of the copy. The server still
  asks for a fetch of the branch, which may be back. A branch that the clone has
  always comes before its copy.
- A scope that was moved to the branch, or stored on it, since a check last found
  the branch gone waits for that fetch first, up to 10 seconds, and gets the copy
  if it doesn't bring the branch. While no scope names a branch, no check removes
  its copy when the branch is back.
- A client that holds another commit gets a 503 with `Retry-After`, and keeps the
  policy it has: its commit may be a newer one than the copy's.
- When there is no copy, or Redis doesn't give it within
  [`OPAL_SCOPES_STORE_READ_TIMEOUT`](/getting-started/configuration#opal_scopes_store_read_timeout),
  the answer is the 503 or 409 that it is without copies.
- The clients of a scope that was refused its policy may not ask again by
  themselves. For an hour after the last refusal the server looks every 10
  seconds whether there is a copy by now, and then tells the clients of that
  scope to fetch it, once for each copy that was stored. If Redis doesn't give
  them the copy then, they are told of it again after a minute.
- When the repository has the branch again, the next fetch brings it, and all of
  the branch's scopes are told of its commit.
- A scope that isn't stored gets the default scope's policy, and never from a
  copy.

The counter `opal_server.scopes.policy_from_copy` says how often a copy was
served, and why not.

Before you set it:

- **Look for branches that are lost already.** To change the setting you restart
  the servers. If their disks are replaced too, the last clone with a lost branch
  can go before a server with `redis` has copied it. So turn on the remote check
  first, and push the lost branches again or move their scopes, until the gauge
  `opal_server.scopes.lost_branches` is 0. Or restart one server after the other
  on the disk it has.
- **Policies get into Redis.** Encrypted, they are there and in its backups for up
  to 7 days after the last check that found the branch gone.
- **Redis needs the room.** All copies together take at most
  [`OPAL_SCOPES_KEEP_LAST_POLICY_MAX_MB`](/getting-started/configuration#opal_scopes_keep_last_policy_max_mb).
- **What a full Redis does depends on its `maxmemory-policy`.**
  - With a `volatile-*` policy it removes copies, and never a stored scope: only
    keys with an expiry are removed, which copies have and scope records don't. A
    copy that was removed is stored again at the next check, by a server whose
    clone has the branch.
  - With an `allkeys-*` policy it can remove stored scopes too. Don't use one for
    OPAL's Redis.
  - With `noeviction` it removes nothing and refuses every write, `PUT /scopes`
    included.

  So use `volatile-lru` or `volatile-ttl` for a Redis that OPAL shares with
  others, and one of these or `noeviction` for a Redis of OPAL's own.
- **A Redis user limited by an ACL** needs the keys `permit.io/PolicyCop*` and the
  commands `GET`, `GETRANGE`, `SET`, `DEL`, `EXISTS`, `EXPIRE`, `HGET`, `HSET`,
  `HDEL`, `HINCRBY`, `HSCAN` and `EVAL` for them.

While a branch is lost, don't change the git credentials of its scopes. A scope
with other credentials gets another clone, which can't have the branch, and no
copy that was made with the earlier ones.

Not covered is a new server with an empty disk while the git host is down: there
are only copies of branches that a repository lost, not of all policies.

To go back, set `disk` or `off`, or an earlier release. What is in Redis then
ends by itself, the copies within 7 days and the list within an hour. Servers
with another value, and earlier releases, neither read nor change it.

### Upgrading from 0.9.x or a 0.10.0 release candidate {#upgrading-from-0100}

For what to upgrade first, and how to go back, see
[Order of the upgrade](/release-updates#order-of-the-upgrade).

0.9.x fetched scope sources with libgit2, and so did the 0.10.0 release candidates unless
`OPAL_SCOPES_GIT_FETCH_WITH_CLI` was on (0.10.0-rc.7 fetched some sources with git whatever the
setting). From 0.10.0 scope sources are fetched with git only, with one clone per repository,
and neither `OPAL_SCOPES_GIT_FETCH_WITH_CLI` nor `OPAL_SCOPES_REPO_CLONES_SHARDS` is read:

- A server in scopes mode does not start without git 2.32 or later and
  `/bin/sh`. A server installed from the Python packages needs git on its
  `PATH`.
- A server whose environment sets `OPAL_SCOPES_GIT_FETCH_WITH_CLI` to a false
  value fetches with git all the same, and one that sets
  `OPAL_SCOPES_REPO_CLONES_SHARDS` above 1 keeps one clone per repository. It
  names them in one WARNING at start (`... no longer read: scope sources are
  fetched with git, with one clone per repository. Remove ...`): remove them.
- A server that restarts on the same `OPAL_BASE_DIR` fetches an earlier
  release's first clone of each repository (the directory whose name ends in
  `-0`) without cloning again when that clone holds `.git/opal-clone-id.json`;
  with `OPAL_SCOPES_GIT_CLONE_PER_CREDENTIALS` on (the default), a clone
  without it, such as one 0.9.x made, is cloned again once (see the change to
  clones kept per credentials above). The clones of the other shards
  are no longer used; remove them by hand, or let the orphan sweep remove them
  ([Clones no scope uses](#clones-no-scope-uses)). The sweep removes none
  while more than `OPAL_SCOPES_ORPHAN_SWEEP_MAX_SHARE` of the clones (half, by
  default) are unused, as they can be after the upgrade with
  `OPAL_SCOPES_REPO_CLONES_SHARDS` at 3 or more, or at 2 or more on a 0.9.x
  server whose sources have credentials: every look is then refused (outcome
  `refused`, with a WARNING that speaks of a store that lost its scopes) until
  you remove them by hand, or set the share to 1 for one restart. A Kubernetes
  pod on an `emptyDir` starts with an empty volume and makes one clone per
  repository.
- The clone timeout is hard: a clone still running at
  `OPAL_SCOPES_GIT_CLONE_TIMEOUT` is stopped and never lands, where libgit2
  let a slow clone finish in the background. Measure a clone of your largest
  repository and set the timeout above it, with room to spare. A value below
  `OPAL_SCOPES_GIT_FETCH_TIMEOUT` stops the server. The pre-fork preload waits
  for each clone, so a start can take up to this timeout and, since 0.10.1, a
  clone's first try before it, plus `OPAL_SCOPES_GIT_CLI_KILL_GRACE` for each,
  while a remote stalls: size startup probes for it (by default 750 seconds,
  where a libgit2 clone gave up after 120).
- git reads neither the system's nor the user's git config (a `url.insteadOf`
  there no longer applies), and OpenSSH refuses a git server that offers only
  an `ssh-rsa` host key, which libgit2 accepted.
- SSH host keys that a 0.10.0 release candidate recorded for the sources it
  fetched with libgit2 (the default scope, sources on
  `OPAL_SCOPES_GIT_ALLOWED_HOSTS` hosts, and sources that name an IP address),
  in `git_sources/.libgit2-home/.ssh/recorded_known_hosts`, are carried over:
  before the first git op on such a host that has no record of its own, the
  server copies the host's keys from that file into its record (see
  [SSH host keys](#ssh-host-keys)). Those hosts stay pinned, and a changed key
  is still refused. A server that starts with an empty `OPAL_BASE_DIR`, such as
  a pod on an `emptyDir`, has nothing to carry over.
- A fetch no longer brings every branch: a clone that missed a refresh of a
  scope catches up when another server announces the commit, at the next fetch
  of that scope's branch, for any scope on it, or at the next sync pass, not at
  a fetch of another branch.
  `FETCH_HEAD`'s age is still that of the clone's
  last fetch that succeeded, of whatever branches.
  `OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES=0` makes every fetch fetch
  every branch, as earlier releases did.
- A policy request with no `base_hash` (a client that holds no policy yet)
  now asks every server to fetch the scope's branch. In 0.10.0 it also waits up to
  `OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS` (10 seconds) for this server's
  fetch. Since 0.10.2 the default is `0`, and it waits only when you set more. In
  such a wait only a fetch that started after that ask counts. A server worker
  asks at most once per clone and branch per that time (a scope that a
  `PUT /scopes` moves to another repository or branch asks again): a request
  within it of the worker's last ask takes that ask's fetch, so a commit
  pushed after that fetch started reaches such a client at the scope's next
  sync. Any client
  allowed to read the scope's policy can now make the servers fetch. Usually
  it waits one fetch and a broadcast round trip. When that fetch fails or runs
  past the wait, or the request finds the server at
  its in-flight cap (or its token at its share of it) before any fetch of the
  branch succeeded within the wait, a branch the clone does not have is a 503
  with Retry-After 5, where earlier releases answered 409 at once.
- A policy request whose `base_hash` the server's clone has not reached (a
  client holding a newer commit than that server) now waits for that
  server's fetch of the branch too, and where earlier releases sent it the
  full bundle of the clone's older head, it now gets a 503 with Retry-After 5
  unless the fetch brings the commit, or a fetch shows that the branch does
  not hold it (then the full bundle, as before).
  In 0.10.0 `OPAL_SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS=0` turned this off. Since
  0.10.2 it doesn't.
- A request for a missing scope's policy or data now counts
  `opal_server.scopes.missing_scope`, besides its WARNING (see
  [A missing scope](#a-missing-scope)). `OPAL_SCOPES_MISSING_SCOPE` is
  `default`, which serves the `default` scope's policy, as earlier releases
  did. Set it to `not_found` once whatever
  writes the scopes puts a lost one back (for example from
  `OPAL_SCOPES_MISSING_SCOPE_WEBHOOK_URL`), so that a client whose scope is
  lost keeps its own policy. Either is taken in any case; any other value
  stops the server at startup, with `OPAL_SCOPES` on or off.
- The orphan sweep, new in 0.10 (see
  [Clones no scope uses](#clones-no-scope-uses)), keeps the clones readiness
  waits for (`OPAL_SCOPES_READY_REQUIRED_REPOS`), reads the store's keys as
  well as its records, removes a clone's lock file, hung-op markers and
  half-made clone directories with it, and removes a clone only under its locks
  (a release candidate removed one without them with libgit2, where they cannot
  be taken). One it cannot remove is tried again after one interval, then two,
  four and so on; after a refusal it waits for the store to stop growing.
- Scope records are still stored as their JSON, and a scopes server now logs
  a WARNING at start that says so. To store them encrypted, set
  `OPAL_SCOPES_SECRETS_KEY` once every server that uses the Redis runs 0.10.0
  (see [Encrypting the stored scopes](#encrypting-the-stored-scopes)), and
  turn it off again before you move a server back to an earlier release.

### OpenShift and other arbitrary user ids

OpenShift runs a container under an arbitrary user id in group 0, whatever
user the image names. From 0.10.0 the images run that way as they are:

- Group 0 has the `opal` user's access to `/opal`, `/opal/backup` and
  `/opal/.ssh`, where OPAL writes at run time.
- A user id with no entry in the user database gets `HOME=/` from the
  runtime (or no `HOME`), and the defaults under `HOME` (`OPAL_BASE_DIR`,
  where the scope clones are, and the policy repository's SSH key file) would
  then be under `/`, which only root can write. The images' start script gives
  such a process `HOME=/opal`, unless `/.local` or `/.ssh` exists (a volume
  mounted where the default pointed before). Root and `opal` keep their own
  `HOME`. A container command that does not go through the start script
  (any other than the image's default, `./start.sh`) gets no such `HOME`: set
  `OPAL_BASE_DIR`, or `HOME=/opal`, for it.
- A user id outside group 0 (a pod whose `runAsGroup` is another group) gets
  no write access to `/opal`, and neither does any user id under a read-only
  root filesystem: put `OPAL_BASE_DIR`, `OPAL_POLICY_REPO_CLONE_PATH` and
  `OPAL_AUTH_JWKS_STATIC_DIR` on volumes the user id can write.
- An image built on the official one that adds a directory under `/opal` as
  `opal`, as `pip install --user` adds `/opal/.local` (where `OPAL_BASE_DIR`
  is), gives group 0 the same access to it as root:
  `chgrp -R 0 /opal/.local && chmod -R g=u /opal/.local`.
- `ssh` does not run under a user id with no entry in the user database
  (`/etc/passwd`). CRI-O, OpenShift's container runtime, adds an entry for
  the user id, so SSH sources work there. Docker and containerd add none:
  under a user id the image does not name, every scope source fetched over
  SSH fails (the server logs it at ERROR at start), and so does a policy
  repository tracked over SSH outside scopes mode; HTTPS sources are not
  affected. Run the server as the image's own user, or give
  the user id an entry with `nss_wrapper` (its `LD_PRELOAD` and
  `NSS_WRAPPER_*` variables reach git and ssh).
