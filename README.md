# zetkin-cli

Private, typed Python access to the Zetkin Platform API. The project contains:

- synchronous and asynchronous Python clients;
- complete generated coverage of the public v1 endpoint catalog;
- typed v2 services derived from the current Zetkin web application;
- OAuth 2.0 login with OS-keyring token storage;
- organizer-friendly commands plus a raw API request command.

## Install

The repository uses [uv](https://docs.astral.sh/uv/):

```console
uv sync --all-groups
uv run zetkin --help
```

After the private repository has been cloned elsewhere, the CLI can also be installed
as a tool:

```console
uv tool install git+https://github.com/pawelchcki/zetkin-cli.git
```

## Authenticate

For a read-only trial, sign in at <https://app.zetkin.org/login>, open your browser's
developer tools, and find the `zsid` cookie under Application/Storage > Cookies for
`app.zetkin.org`. Copy only its value, then enter it at the hidden terminal prompt:

```bash
read -rsp 'Zetkin zsid cookie: ' ZETKIN_SESSION_COOKIE; echo
export ZETKIN_SESSION_COOKIE
.venv/bin/zetkin auth status --verify
.venv/bin/zetkin org show 1
.venv/bin/zetkin people list 1 --per-page 5
```

Browser session access uses the web app's API proxy and defaults to GET and HEAD.
It takes precedence over OAuth tokens, skips the OS keyring, and supports v1 and v2
reads. The cookie stays in memory and is omitted from output, including response
headers. Treat it as a password: do not paste it into chat or commit it. When it
expires, sign in again and supply the new value. Run `unset ZETKIN_SESSION_COOKIE`
to stop using it. This mode currently supports only the production instance.

### First duplicate merge

`people merge` defaults to a read-only plan. It currently accepts exactly two
identical contacts with the same nonempty `ext_id`, no linked user account, and
no tags, notes, timeline entries, or journey instances. Conflicts require separate
review. It independently checks the root and every descendant organization.

```console
zetkin people merge 1 10 20 --primary-id 10
zetkin people merge 1 10 20 --primary-id 10 --execute --backup ../backup/SNAPSHOT
```

Execution verifies the backup, saves private before/after journals, and attempts
the native merge exactly once. In browser mode only this command opts into POST
on the specified organization's merge endpoint; other writes stay blocked. It
checks the resulting party ID, person/custom fields, connection settings, and
visibility in every organization, including absence from unrelated branches.
Zetkin may assign a new contact ID. If a POST or verification fails, inspect the
journal and current server state before another attempt: a timeout can occur
after a merge has committed. There is no automatic rollback or retry.

For reviewed pairs, `people merge-batch ORG --candidates FILE --backup SNAPSHOT`
plans the batch. The JSON file contains a `candidates` array whose entries have
`ids: [PRIMARY_ID, OTHER_ID]`. Add `--execute` to merge. Candidates cannot overlap.
The backup is verified once; each pair gets fresh checks and a separate journal.
Only GETs run concurrently. Merges run sequentially and the entire batch stops
on the first failure, before attempting any later pair.
Within a batch, the preceding merge's verified lists can serve as the next
baseline for up to 30 seconds. Selected contacts and their metadata are always
read again; actual lists after every POST verify all IDs in every scope.

### Contact quality audit

`people audit-quality` reads a saved merge state without contacting Zetkin:

```console
zetkin people audit-quality 1 --state /path/to/after.json --output-file /path/to/audit.json
```

The private output file must not already exist. The report lists whitespace
corrections, missing contact channels, values needing review, and duplicate party
IDs. Candidate pairs still require fresh checks of activity, custom fields, and
organization connections before execution. Syntax checks cannot establish whether
an address or phone number is current, and a missing country is never inferred.

For a reviewed pair, `people merge ... --compatible-fields` can combine matching
nonempty values, fill blanks from the other record, and remove excess whitespace.
It treats `null` and an empty string as blank. Custom fields can fill blanks when
their definitions and nonempty values agree. Different nonempty values, linked
accounts, conflicting custom fields, and activity still stop the merge. Verification
checks every resulting value and organization. Batch candidates can opt into this
mode with `"compatible_fields": true`; the default remains exact field equality.

`people clean-names ORG` reads every organization and saves a private whitespace
cleanup plan. Add `--execute --backup SNAPSHOT` to apply it. Each PATCH is limited
to the exact contact and name fields in that step, and can only remove excess
whitespace. It preserves spelling, case, and accents. Each step captures contact
metadata and verifies all contacts in all scopes, stopping on the first error
without retrying. Ordinary browser requests remain read-only.

`people merge ... --preserve-account` explicitly allows two or three records with exactly one
linked account. It puts that contact first in `objects`, following Zetkin's
[legacy organizer implementation](https://github.com/zetkin/organize.zetk.in/blob/629bb4c4a586935ea66678fd28188b30a5bee4f1/src/components/panes/MergePeoplePane.jsx).
The resulting contact must retain that exact internal ID and its account marker,
while preserving the party ID and compatible contact data. It also verifies the
organization user lists and the identified user's profile and verification
settings before and after. It never updates credentials or global account data.
Activity, multiple linked accounts, conflicting nonempty data, or incompatible
connection settings still stop the operation. When only `follow` differs, the
existing account holder's choice must survive. Batch candidates opt in with
`"preserve_account": true`. Start with a single pair before attempting a batch.

`--preserve-activity` supports tags and an action timeline with at most one timeline
owner. That contact is placed first and must retain its ID. If it
also has a linked account, add `--preserve-account`; both must belong to the same
contact. Every scoped tag value and complete timeline entry must survive. The
only normalized timeline reference is the retained person's contact ID/name.
Tag associations are combined without conflicting values. Multiple timeline owners,
notes, journeys, and unsupported timeline events stop
the operation. Batch candidates opt in with `"preserve_activity": true`.

For explicitly reviewed conflicting contact values, repeat
`--prefer-primary-field FIELD` to select the nonempty value from the unlinked party
source identified by `--primary-id`. The allowed fields are names, email, phone,
alternate phone, and address fields; account identity, party ID, and custom-field
conflicts cannot be overridden this way. Batch candidates use
`"prefer_primary_fields": ["email"]`. Original values stay in the before journal.

`--shared-timeline` combines event histories on the retained account contact.
Entries for the same event must agree. It compares complete participant,
response, and reminder collections, rejects conflicting
attendance metadata, and verifies availability counts after duplicate event rows
collapse. Availability also includes respondents who are not booked participants.
Original reminder log entries and sent timestamps must survive the native merge;
the API does not support editing the computed `reminder_sent` marker directly.

`--match-by-contact` explicitly permits two or three records sharing the same
full name and valid nonempty email in every scope. Every root record matching
that identity must be reviewed together. Other nonempty contact fields must
agree, differing party IDs are rejected, and an existing party ID must come from
the primary source. A missing party ID stays empty. Account, activity, backup,
and organization checks still apply. Batch candidates use
`"match_by_contact": true`.

`--contact-match-field phone` uses a full-name/phone match instead of email and
additionally requires a party ID on the primary source. Country prefixes are
never inferred. Other conflicting values need explicit field preferences.

`--contact-match-field email-phone` requires both channels to agree and an
authoritative party ID. It allows given names differing only in diacritics and
family names that add another matching name component; changing the saved name
still requires an explicit primary-field preference. Different given names or
unrelated surnames are rejected even when channels match.

For an import without a party ID, `--reviewed-import-source` allows phone matching
only with an explicit primary email preference and a non-account primary record.
Use it after confirming which imported email should be retained. The full name
and phone must agree, no party ID is invented, and login account data is checked
separately from the chosen contact email.

`--same-account-profiles` is limited to two linked contact profiles proven to
resolve to the same scoped user ID. Distinct login accounts cannot be combined.
It verifies that only identical duplicate user-list rows collapse. A known HTTP
500 for that duplicated user's scoped detail may be recorded before merging,
but the detail must be readable afterward and its identity fields must match
the original user data. Previously readable verification flags must remain
unchanged; flags hidden behind the original error are recorded after repair.
Account-list verification also checks newly inherited visibility: when an account
contact joins an existing regional contact, only that same account row may appear
in the regional user list. Its details must match the original root account;
all unrelated account rows and existing account details remain unchanged.

For OAuth login with securely stored, refreshable tokens:

Obtain an OAuth client pair from Zetkin and export it locally. Never commit these
values:

```console
export ZETKIN_CLIENT_ID=...
export ZETKIN_CLIENT_SECRET=...
export ZETKIN_REDIRECT_URI=http://127.0.0.1:8765/callback
zetkin profile add production --redirect-uri "$ZETKIN_REDIRECT_URI"
zetkin profile default production
zetkin auth login
zetkin auth status --verify
```

The CLI does not include shared OAuth client credentials. Contact Zetkin Foundation
to register a client, including the exact redirect URI you will use. Running
`auth login` without this configuration prints setup instructions and exits with
status 3.

If the registered redirect URI is local, `auth login` listens for one callback. For
other redirect URIs, or if the listener cannot bind, paste the final redirected URL.
OAuth state is always checked. Tokens are stored in the operating-system keyring;
there is no plaintext fallback. Use `--no-store` for a one-off login, or set
`ZETKIN_ACCESS_TOKEN` for non-interactive use.

Profiles contain only a base URL and redirect URI. The default base URL is
`https://api.zetk.in`; use a separate profile for development instances.

## CLI examples

```console
# Friendly commands
zetkin org list
zetkin people list 1 --all --output jsonl
zetkin people show 1 123
zetkin tag add 1 123 9
zetkin smart-search matches 1 42
zetkin campaign list 1
zetkin area list 1
zetkin canvass assignments 1

# Safe mutations; JSON may be inline, @file, or @-
zetkin people create 1 --first-name Clara --last-name Zetkin
zetkin people update 1 123 --data @person-patch.json
zetkin people delete 1 123 --yes

# Any API resource, including endpoints not modeled yet
zetkin request GET /orgs/1/people --api-version 1 --param pp=20
zetkin request POST /orgs/1/search/person --data '{"q":"Clara"}'
zetkin request GET /orgs/1/areas --api-version 2

# Binary responses require an explicit destination
zetkin request GET /orgs/1/avatar --output-file avatar.png
```

Output defaults to a table on a terminal and JSON when piped. Override with global
`--output table|json|jsonl`. The request command rejects absolute URLs and prevents
overrides of authentication, host, and content-length headers.

## Back up people and metadata

```console
zetkin backup people 1 --destination ../backup
zetkin backup people 1 --resume ../backup/zetkin-1-TIMESTAMP
zetkin backup verify ../backup/zetkin-1-TIMESTAMP
```

The backup follows the root organization's descendants and uses GET requests only.
It saves original join submissions (including accepted submissions), full person
records, custom fields, tags, notes, timelines, organization connections, journeys,
and related organization resources. Raw API responses retain unknown fields,
response envelopes, and related metadata. `datasets/` contains collection exports;
`requests.json` maps requests to their raw response files.
Records explicitly owned by organizations outside the selected subtree are
excluded before writing responses or following references. The manifest records
these scope exclusions; this also handles legacy endpoints that return data from
other organizations despite an organization-specific URL.
An interrupted snapshot can be resumed with `--resume`; previously saved successful
responses are checked against their hashes and reused. Completed snapshots stay
unchanged. `requests.jsonl` journals responses as they arrive.

Each snapshot has a manifest describing counts and unavailable endpoints, plus
SHA-256 checksums verified after export. Files use owner-only permissions. Session
cookies and authentication headers are excluded. Snapshots may contain other
sensitive API data, such as join-form configuration, and belong outside Git.

This is an export of the data your account can read, collected over time. The
manifest records unavailable resources and interrupted runs. Image/attachment
contents and server-internal or deleted history are outside this metadata backup.
Automatic restoration is not implemented.

## Python SDK

```python
from zetkin_cli import ZetkinClient

with ZetkinClient.from_env() as client:
    current_user = client.v1.current_user()
    people = client.v1.people.list(org_id=1, per_page=100)
    areas = client.v2.areas.list(org_id=1)

    org = client.for_org(1)
    person = org.people.get(123)

    # Every documented v1 method/path is also statically present under ops.
    raw = client.v1.ops.get_orgs_by_org_id_people_by_person_id(org_id=1, person_id=123)
```

Async callers use `AsyncZetkinClient` and `async with`. Known response fields are
validated with Pydantic while additive server fields are retained. Where Zetkin does
not publish a schema, operation methods deliberately return `JsonValue` rather than
guessing a structure.

## Development

```console
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run pytest
uv run python scripts/generate_v1.py --check
uv build
```

To refresh the v1 catalog from its pinned upstream source, update the source commit in
`scripts/generate_v1.py`, then run `uv run python scripts/generate_v1.py --refresh`.
Review the catalog and generated diff together.

See [docs/api-sources.md](docs/api-sources.md) for the exact coverage boundary.

