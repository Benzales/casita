# MCP Server

`casita mcp` exposes the search over the [Model Context
Protocol](https://modelcontextprotocol.io) on stdio, so an MCP client
(Claude Code, Claude Desktop) can answer questions about the data without
anyone remembering which verb takes which flag.

```bash
uv sync --extra mcp
uv run casita mcp --list-tools          # print the surface, serve nothing
uv run casita mcp --db fixtures/demo.sqlite   # serve on stdio
```

The implementation is `src/casita/mcp_server.py`; the CLI verb is a thin
wrapper that resolves the database paths and hands stdio to the server.

## Read-only on purpose

Every tool reads. None of them scrape, enrich, publish, vote, eliminate,
ingest, or undo.

That is the design decision, not an accident of scope. A chat client turns
one sentence into a tool call, and casita's mutating verbs either spend real
money — Google Routes, Gemini, Firebase — or move a listing through the
funnel in a way that is hard to notice afterwards and easy to repeat. The
read-only half of the system is the half worth handing to a model. The half
that spends money stays behind a command someone types on purpose.

The rule is enforced structurally rather than by convention:

- every database is opened through `anchors.listings_connection` — a
  `file:...?mode=ro` SQLite URI — so a stray `INSERT` raises instead of landing
- `storage.connect()` is never used — it runs `CREATE TABLE` and the column
  migrations, which are writes
- each tool is registered with `read_only_hint=True`, so a client can see the
  promise without reading the source

`tests/test_mcp_server.py` asserts all three: that a write on a tool
connection raises, that the database is byte-identical after calling every
tool, and that no mutating verb name appears in the registered surface.

If you want the write verbs reachable from chat too, that is a deliberate
widening of the blast radius — add them knowing what they cost.

## The tools

| Tool | Answers |
| --- | --- |
| `latest_run` | How fresh is this data, and is it the demo fixture? Run counts, inventory by source and funnel status, and the count of unmerged duplicates. |
| `list_listings` | What is still open under $6k with two beds and a yard? Filters on price, beds, dog policy, yard, neighborhood, funnel status, and LLM rank. |
| `get_listing` | Everything about one place: facts, the ranker's reason, Gemini's read of the photos, funnel state, vote tally. |
| `listing_routes` | How far is it from a beach, a bakery, a trailhead? Cached minutes only, tagged `api` or `haversine`, with `on_card` marking the one route per group that survives `walk.preferred_or_nearest` — the closest anchor, or a [preferred one tied with it](ranking.md#which-anchor-gets-named). |
| `listing_history` | When did we pass on this, and why? Votes with reasons, the action log, and a message timeline. |
| `route_anchors` | Which anchors am I being measured against? The same report [`casita anchors`](routing.md#inspecting-the-anchor-sets) prints. |

Six tools rather than twenty narrow ones: an MCP tool description *is* the
interface, and a model picks better from a short list of well-described tools
than from a long list of near-duplicates. `list_listings`, `get_listing`, and
`listing_routes` accept a listing key (`zillow:63095237`), a review-site slug,
or the trailing source id — the same identifiers `casita vote` takes.

Neither route tool has its own copy of the route-joining logic:
`route_anchors` is `anchors.build_report` and `listing_routes` is
`anchors.build_listing_report`, the same functions behind
[`casita anchors`](routing.md#inspecting-the-anchor-sets) and `casita anchors
--listing`. The MCP view and the terminal view cannot drift apart.

`latest_run` reports `pending_duplicates` — the same read-only count
`_render_site` warns about. It is a count, not a merge: merging is `casita
dedup`, which writes, and so is not reachable from here.

Listings are returned in review order, the same order the static site uses:
active funnel first, then up-voted favorites, then LLM rank, then unranked
arrivals, then filtered, with eliminated leads at the bottom.

## What does not leave the database

Landlord phone numbers and email addresses are never returned. Free text —
descriptions, vote reasons, status notes — passes through the same redaction
the published site applies, so a phone number pasted into a description comes
back as `[redacted]`. `listing_history` returns message direction, sender,
channel, and timestamp, but not the message bodies.

An MCP client sends tool results to a model. The contact details are one CLI
command away for the person who actually needs to place the call.

## Databases

The server reads two SQLite files and never creates either one:

| | Resolution order |
| --- | --- |
| Listings | `--db`, then `$CASITA_DB_PATH`, then `./casita.db`, then the committed demo fixture |
| Route cache | `--route-cache`, then `$CASITA_ROUTE_CACHE_DB`, then `~/.casita/routes_cache.sqlite`, then the listings database |

The fixture fallback is what makes `casita mcp` answerable on a fresh clone
with no credentials and no search behind it — the fixture carries `listings`
and `walk_cache` in one file. `latest_run` reports `is_demo_fixture` so a
model never presents sample data as a live search.

An explicit `--db` is never second-guessed: a missing file is an error, not a
reason to quietly answer about somewhere else.

## Registering it with a client

Claude Code, from the repo root:

```bash
claude mcp add casita -- uv run --directory /path/to/casita casita mcp
```

Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "casita": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/casita", "casita", "mcp"]
    }
  }
}
```

Add `"--db", "/path/to/casita.db"` to the args to point it at a real search
instead of the fixture. The server writes nothing to stdout except the
JSON-RPC stream — the startup line goes to stderr, which is why a client sees
a clean handshake.

## The dependency

`mcp` is an optional extra, not a core dependency:

```toml
[project.optional-dependencies]
mcp = ["mcp>=2.0.0"]
```

The SDK pulls in a web-server stack (starlette, uvicorn, jsonschema) that the
demo path never touches, and the point of the default install is that it stays
lean and credentials-free. It is also listed in the dev dependency group, so
`uv sync` gives contributors a working server and `make check` exercises it.

`casita mcp` without the extra installed prints how to install it and exits 1,
rather than failing on an import three frames deep.

## Ways This Could Go Further

The tools return JSON that a model reads well but a person reads only
grudgingly. MCP resources (rather than tools) would suit the anchor report and
the run summary, since both are documents more than they are queries. A prompt
that seeds the "which of these should I see this weekend" question would save
retyping it. And `list_listings` currently ranks in Python after filtering in
SQL, which is fine at a few hundred listings and would need revisiting well
before it stopped being fine.
