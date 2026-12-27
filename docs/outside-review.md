# Outside review: get an independent review of a pull request built somewhere else

Graphban's reviewers work independently of the builder. A reviewer reads the branch, runs
the tests, breaks something on purpose to see a test catch it, and then signs off or sends
the work back with a reason. Outside review offers the same review for work built in another
tool, such as Unbound, another MCP client or a person. That tool hands Graphban the pull
request in one call, `request_review`, and an independent reviewer takes it from there
(GRPH-P149).

**Whose server.** Each outside builder runs reviews on **their own** Graphban box with their
own Claude account. Their code never leaves their machines and accounts, and they pay their
own token costs. Nobody sends a pull request to someone else's box to be reviewed.

Setup takes four steps, in this order:

1. [A project for the repository](#1-a-project-for-the-repository)
2. [The GitHub App, so the box can read the pull request](#2-the-github-app)
3. [A reviewer that is running](#3-a-reviewer-that-is-running)
4. [Connect the MCP client with a key that carries the `misc` tier](#4-connect-the-mcp-client)

Then [ask for a review from Unbound](#asking-from-unbound), or from any client by
[calling the tool](#calling-request_review).

## 1. A project for the repository

`request_review` reviews pull requests only in a repository the project owns. The project
owns a repository when it is the project's repository URL, is in the project's `repos` list,
or is granted to the project by a GitHub installation (step 2). A pull request in any other
repository is refused, and the refusal names the repositories the project does list.

Create the project, or open an existing one. Then set its repository under **Settings →
Project**, in the form `https://github.com/<owner>/<repo>`.

Pull requests from forks are not reviewed. The head branch must be in the same repository as
the pull request's target. Otherwise the request is refused, and the refusal names the fork.

**Turn outside review on for the project.** It is off until a person turns it on, because
what it allows is code nobody on this box wrote, run on this box's machines. A signed-in
owner or admin of the project turns on the rule `review.outside_review` under **Settings →
Rules**, and lists there the package sites (`host[:port]`) the reviewer may reach to install
what the tests need. An API key or an agent cannot turn it on. While it is off,
`request_review` is refused and the refusal names who can turn it on; on a box whose rule
pack does not carry the rule yet, the refusal says that instead ([Rules](rules.md)).

## 2. The GitHub App

The box reads the pull request's changed files from GitHub, so it needs a token that can
read the repository. The supported way is the org's GitHub App. A box operator connects it
at **Settings → This box → GitHub** using GitHub's manifest flow, which creates the App in your own
org, so the box never holds a key someone else owns. Install the App on the repository, then
press **Check reach**. The repository's row should read reachable. The App's permissions and
the flow are listed in the
[API reference → The org's GitHub App](api-reference.md#the-orgs-github-app-grph-2631-prd-134).

The fallback is a box with no GitHub installation at all. Such a box uses `GITHUB_TOKEN` from
its environment ([configuration](configuration.md)). For a private repository, that token
needs read access to the repository's pull requests.

If the box has no token for the repository, `request_review` is refused and the refusal
names why. Nothing is filed.

## 3. A reviewer that is running

`request_review` files an item in `review`. A reviewer has to be running to pick it up. The
reply to the call says whether one is: `reviewer.running` is `true` and names the agent, or
it is `false` and `reviewer.detail` says that nobody will take the item until a reviewer
starts.

The simplest standing reviewer is the fleet's review watcher, run from a clone of the
repository on the same box:

```bash
export GBFLEET_API_KEY=gb_sk_...       # a planner key for the project
gbfleet until --on review-ready --allow-outside-review \
  --server https://<your-box> --project <project-id> \
  --repo /path/to/clone --adapter claude
```

For each review item that nothing else owns, it starts one review-only child. The child runs
on this box's Claude login, so the review spends this builder's tokens and nobody else's.

`--allow-outside-review` is required: without it the watcher never starts a reviewer for a
`request_review` item. With it, each such review runs in a throwaway container that holds
only the pull request's checkout, a key limited to that one review, and a Claude access
token — no home folder, no GitHub login and no Docker socket — on a network that reaches only
the model provider, Graphban and the package sites listed on the rule. It needs Docker 28 or
later and the `claude` adapter, and a reviewer image you build
([Outside review runs in a container](fleet-adapters.md#outside-review-runs-in-a-container-grph-3053)).
When a review cannot start, the reason is written on the item.
To keep the watcher running after you log out, run it as a service. The
[Fleet on another machine](fleet-remote.md) guide covers that, along with the vendor logins
that cannot be scripted.

The reviewer is never the requester. Whoever calls `request_review` is recorded as the
item's builder, and so is every later caller for the same pull request. `claim_review` and
`sign_off` refuse all of them on that item.

A reviewer on Linux can check only the parts of a change that run on Linux. For example, an
Unbound change to its Apple targets needs a Mac with a recent Xcode for its tests. A point
the reviewer could not check is reported as not checked. It is never reported as passing.

### Repositories with no CI

A repository with no GitHub Actions never reports `suite_green`, so a sign-off would wait for
it forever. A signed-in owner or admin of the project marks the repository as having no CI
and names the command a reviewer runs instead:

```bash
curl -X PUT https://<your-box>/api/projects/<project-id>/no-ci \
  -H "Authorization: Bearer <your sign-in>" -H "Content-Type: application/json" \
  -d '{"test_command": "cargo test --workspace && npm test", "reason": "no Actions"}'
```

Only a person sets it. An API key, an agent's or an MCP sign-in's, is refused, and so is
anything the pull request says. The command runs inside the reviewer's container, without
root. The review-only seat limits what the reviewer can do in Graphban. It does not protect
the machine, so set a command you would run yourself. Send `"test_command": null` once the
repository has CI again.

With the setting on, the reviewer runs the command on the head it reviewed and records the run
on `sign_off`, with `commit` set to that head:

```json
{"kind": "test", "detail": "cargo test --workspace && npm test: 41 passed",
 "passed": 41, "failed": 0}
```

A sign-off without that run is refused, and a run with failures is a bounce. The approving
review on the pull request says that no CI ran and names the command. With the setting off,
`suite_green` is required as it always was, and a run sent on `sign_off` lets nothing through.

A point the reviewer could not check, such as an Apple test on a Linux reviewer, goes in the
sign-off evidence as `{"kind": "note", "not_checked": "<the point>", "detail": "<why>"}`.
The mark is stored on the item, and the sign-off is refused until a person settles the point
at `POST /api/items/<id>/settle-not-checked` with `{"point": "<the point>", "reason": "..."}`.
The reviewer then signs off again, and the verdict names who settled the point. A mark needs the sign-off's `commit`, and a settlement is about that head only: after a send-back and a new push, the same point marked again needs a new settlement. A test command may not contain a backtick, because the verdict quotes it between backticks.

## 4. Connect the MCP client

`request_review` is in an opt-in tool tier, **`misc`**. Tiers decide which tools a key
advertises (see [MCP tools → Tool tiers](mcp.md#tool-tiers)). A key minted without `misc`
does not list `request_review`, so the outside agent never learns that the tool exists.
**Mint the outside agent's key with the `misc` tier:**

- In the UI: open **Settings → API keys**, and on the **Set up** tab find **Mint a key by
  hand**. Open the **Agent key** form. Under **Extra tool tiers**, turn on **Occasional**,
  which is the button for the `misc` tier, then mint the key. Only the agent key form
  offers tool tiers. A link key or a gate key cannot carry one.
- Over REST: `POST /api/api-keys` with `"tool_tiers": ["misc"]`. Add any other tiers the agent
  needs as well.

Copy the key. It is shown once. Then point the client at the box's MCP endpoint:

```json
{
  "mcpServers": {
    "graphban": {
      "type": "http",
      "url": "https://<your-box>/api/mcp",
      "headers": { "X-API-Key": "gb_sk_..." }
    }
  }
}
```

To check the connection, call `get_context`. If the key does not hold the `misc` tier, the
reply lists it under `missing_tiers`, and the tool list does not include `request_review`.
In that case, mint a new key with the tier.

## Calling `request_review`

```json
{
  "pr": "https://github.com/<owner>/<repo>/pull/<n>",
  "acceptance": ["<a point a reviewer checks>", "..."],
  "summary": "<optional: what the change does>"
}
```

- `acceptance` needs at least one point. Without points, a reviewer can judge only style.
- One pull request has one item. When the builder calls again with the same pull request,
  the call returns the same item with the new points added. Points are never removed. Points
  added after a sign-off send the item back to `review`, so a fix on the same pull request
  is reviewed again.
- The reply carries the item `id`, `created`, `added`, `reopened` and `reviewer`.

The full field list and every refusal are under `request_review` in [MCP tools](mcp.md).

## Asking from Unbound

Unbound needs no change. Paste this instruction into the Unbound channel, filling in the
project and box. Its coordinator then asks for a review once a pull request is open:

> When a pull request for this work is open on GitHub, call the `request_review` tool on the
> `graphban` MCP server once. Send `pr` as the pull request's web address
> (`https://github.com/<owner>/<repo>/pull/<n>`). Send `acceptance` as the list of points
> the change must meet, one plain sentence each, taken from the task. Send `summary` as one
> or two sentences on what the change does. Read the reply. If `reviewer.running` is false,
> tell me so in this channel, because nobody will review the pull request until a reviewer
> starts. If the call is refused, post the refusal here and do not retry it unchanged. After
> you push a fix for review findings to the same pull request, call `request_review` again
> with the same `pr`, adding any new points. Do not open a second pull request for the fix.
> Do not merge the pull request yourself because of the review. The pull request's owner
> merges it.

The pull request's owner merges it. Graphban never merges outside work, never builds or
fixes it, and never reviews a pull request from a fork. A label or a comment on the pull
request does not start a review either. If it did, anyone who can comment could spend the
builder's tokens.

## Independent agent, independent person

An independent reviewer is a different **agent** from the builder. That is not the same as
a different **person**. One person running two agents passes agent independence and still
has nobody else checking the work. For each merged change, Graphban reports both results
side by side (`services/person_independence.py`, GRPH-P97):

- **Agent independence** is the sign-off receipt's `independent_review`: the reviewer agent
  is not the agent in `built_by`.
- **Person independence** asks whether a second person acted on the change. Graphban works
  out each actor's person from the key it ran on (`agent.api_key_id` → the key's user). Seat
  keys belong to the planner who minted them, so a solo fleet counts as one person.

Person independence has exactly four results. Only `second_person` is a pass:

| Result | When |
|---|---|
| `second_person` | A different user acted: a reviewer agent on another user's key, an owner close by another user, or a GitHub PR approval by another user that the box has recorded. The result names the user and what they did. |
| `no_second_person` | Every actor resolves to the builder's user. If PR approvals were not recorded for the change, a note says so. |
| `person_unresolvable` | An actor has no `api_key_id`, its key is gone, or the key's user was deleted. |
| `builder_unrecorded` | The item has no `built_by`. |

A key still resolves to the user who owns it after the key is revoked or the person leaves the
project. A result Graphban cannot work out is never reported as a pass. The check only
reports. It never refuses a sign-off, a merge or a close.
