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
> server's git op left them.

### Use a REST API call to create or change a scope

In this scenario, we create two different scopes (_internal_ and _external_),
that, for example, can be used for an internal and external facing app.
The _internal_ scope uses policies located in the _internal_ directory,
and _external_ uses policies defined in the external directory. We can set
different directories, different branches, different repositories, and any
other setting.

The authorization used in this example are GitHub Personal Access Tokens that
can be [generated here](https://github.com/settings/tokens).

```bash
curl --request PUT 'http://opal_server/scopes'
--header 'Content-Type: application/json'
--header 'Authorization: $OPAL_TOKEN'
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
curl --request PUT 'http://opal_server/scopes'
--header 'Content-Type: application/json'
--header 'Authorization: $OPAL_TOKEN'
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

`PUT /scopes` refuses, with 422, a branch name git can't fetch (such as `x~1`
or an empty name), since such a scope can't follow a branch. A scope stored
with such a name before this release keeps being served as it was until it is
changed. A scope whose branch is not on the remote gets no policy
(`GET /scopes/<scope_id>/policy` answers 409), and the server logs
`Did not find target branch on remote: <branch> (<url>)` at ERROR; a sync pass
logs it once for each branch of each clone.

`GET /scopes` and `GET /scopes/<scope_id>` return scopes without their git
`auth`, with any credentials in the policy URL and in each data entry's URL
masked (`https://***@git.example.com/...`, `?token=***`), and every string value
in an entry's `config`, at any depth, replaced by `***` (headers, a connection
string, a nested token). The keys and the structure of `config` stay, and so do
its non-string values and its top-level `fetcher`, the fetch provider's name. A
scope read from them and sent back with `PUT /scopes` stores those masked
values; the stored scope, and the entries `GET /scopes/<scope_id>/data` serves
its clients, keep the real ones.

### Tokens limited to some scopes

With authentication on, a token can carry an `allowed_scopes` claim: a list of
scope ids. `GET /scopes/<scope_id>/policy` and `GET /scopes/<scope_id>/data`
serve a token only the scopes its claim lists, and refuse a token without the
claim.

The routes that manage scopes hold a `datasource` token that carries the
claim to the same list:

- `PUT /scopes` (for the `scope_id` in its body), `GET /scopes/<scope_id>`,
  `DELETE /scopes/<scope_id>`, `POST /scopes/<scope_id>/refresh` and
  `POST /scopes/<scope_id>/data/update` answer 403 for a scope the claim does
  not list, stored or not, before they read or change anything. The server
  logs a WARNING that names the scope.
- `GET /scopes` lists only the stored scopes the claim lists.
- `POST /scopes/refresh` answers 403, since it syncs every scope. Refresh each
  of the token's scopes with `POST /scopes/<scope_id>/refresh`.

Scope ids are compared whole: a claim that lists `acme` does not allow
`acme:prod`. A claim that is not a list is refused with 403 on every scope
route. A token without the claim may manage every scope, and with
authentication off (no `OPAL_AUTH_PUBLIC_KEY`) no route reads the claim.

### Launch OPAL Client with a scope

```bash
docker run -it \
  --env OPAL_CLIENT_TOKEN \
  --env OPAL_SERVER_URL \
  --env OPAL_DATA_TOPICS \
  --env OPAL_SCOPE_ID=internal \
  -p 7766:7000 \
  -p 8181:8181 \
  permitio/opal-client
```

With authentication on, a scoped client's token names the scopes it may read
in its `allowed_scopes` claim (a list of scope ids), which
`GET /scopes/<scope_id>/policy` and `GET /scopes/<scope_id>/data` check. The
same claim limits the client's pub/sub connection (`/ws`): it may subscribe to,
or publish on, only those scopes' policy and data topics
(`<scope_id>:policy:...` and `<scope_id>:data:...`), and a call that names
another scope's topic is refused whole, with a warning in the server's log that
names the topics. Unless it is a `datasource` token, a token with no
`allowed_scopes` claim may not subscribe to any scope's topics, as it may not
fetch any scope's policy or data either; such a subscribe is refused the same
way. Subscriptions to topics that belong to no scope are not limited.

Publishing on `/ws` also depends on the token's `peer_type`. A `datasource`
token may publish on any topic, as it may call `POST /data/config` (an
`allowed_scopes` claim on it still keeps it to those scopes' topics). Any
other token, such as a `client` or `listener` token, may publish only on
`OPAL_STATISTICS_ADD_CLIENT_CHANNEL`, where an opal-client reports its
connection, and on its own scopes' topics when it has an `allowed_scopes`
claim. The server refuses any other publish whole: it logs a warning that names
the topics and closes the connection.

Only a `datasource` token may subscribe to the topics opal-server uses itself:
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
100. With authentication off (no `OPAL_AUTH_PUBLIC_KEY`), none of these limits
apply.

:::warning Breaking change in OPAL 0.10: publishing on `/ws` needs a datasource token
Earlier releases let any token publish on any topic over `/ws`. A client token
without `allowed_scopes` can now publish only its statistics, and a refused
publish closes the connection, with a warning in the server's log. Publish
data updates with `POST /data/config` (or `POST /scopes/<scope_id>/data/update`)
and a `datasource` token. opal-client publishes only its statistics, so it
needs no change.
:::

:::warning Change in OPAL 0.10: `allowed_scopes` limits `datasource` tokens on the scope routes
A `datasource` token that carries an `allowed_scopes` claim manages only the
scopes it lists (see [Tokens limited to some scopes](#tokens-limited-to-some-scopes)):
the other scopes' routes answer 403, `GET /scopes` lists only its scopes, and
`POST /scopes/refresh` answers 403. An `allowed_scopes` claim that is not a
list is refused on every scope route, the policy and data routes included, and
scope ids are compared whole. Tokens without the claim are not affected.
:::
