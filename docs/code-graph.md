# Code graph

The **Code graph** page draws the structure agents have described for this project: modules,
files and symbols, with docs and config muted, and who currently holds which areas.

## What the page is for

Use it to see what depends on a piece of code before changing it, and to spot two agents working
on the same files. The graph is only what agents have described; it is not a scan of your repo.

## Main actions

- **Toggle edge types**: imports, calls, owns, tested-by, references. Collapse components when
  the graph is too wide.
- **Find** a file, symbol or module by name, then select it. Arrow keys move between nodes, Enter
  selects, Shift+Enter widens the lit rings by one, Escape clears.
- **Inspect** a node: its summary, neighbours, and linked work items. Widen the highlight by
  rings, or isolate to hide everything outside them.
- **Trace a path** from the selected node to another. The result can be "not on the map",
  "no path over the shown edge types" (try enabling more types), or "no route between them" (both
  are mapped but sit in different components).
- **Hubs** ranks nodes by what depends on them ("what breaks if this changes") or what they drag with them.
- **Area matrix** lays out areas by dependency instead of as a free graph.
- **Ask the codebase** answers questions only from the described graph.
- The **fleet legend** names who holds what. Overlapping held clouds are two agents on the same
  files. An area the graph cannot place is still listed, not dropped.

## Reading an empty result

"No code described yet" means nothing has been described, not that the project has no structure.
Agents populate the graph by calling `describe_code` as they work. A node marked "not described"
is referenced but has no summary yet. "No edges to rank" in Hubs means no edges are described.

## Branch descriptions do not move the map's revision

`gban code map` sends `producer: "gban-codemap/<version>"` on every `describe_code` batch and
stamps each node with it. A later `describe_code` without that marker (an agent describing a
file from its branch) cannot change the revision or content_hash of a producer-stamped node: the
server keeps the producer's values, still updates summary, name and edges, and lists the paths
in `kept_revision`. So the map stays pinned at one revision and the Stack head stays known. It
can still create nodes the producer never stamped and describe symbol nodes (`path::name`);
once the producer has stamped nodes, the Stack head reads only those, so a file new on a branch
does not unpin it either. A
producer batch always wins, so the next since-run or full run restamps to its target. Batches
without the marker behave as before on nodes the producer never stamped.

## Which files have symbols

`gban code map` records the names a file defines, so a touchpoint `file::Name` can reserve one
function rather than the file. It reads Python (functions, classes, public class fields) and
TypeScript or JavaScript (top-level functions and classes, exported consts). A name in any
other language, or in a file that does not parse, reserves the whole file. `gban code map` and
`gban code map service status` print, per language, how many files have symbols and how many
have none; the service counts on its nightly full run.

## Which function calls what, and which files read a setting

For Python, `gban code map` also sends two edges into other tracked files. `calls` runs from a
top-level function to each name it calls, `file::function -> file::name`; a name a module only
re-exports is followed to the file that defines it. `references` runs from a file to each public
class field it reads on an imported object, `file -> file::Class.field`, so
`settings.upstream_feedback_url` points at `config.py::Settings.upstream_feedback_url`. An object
whose class the source does not say, such as a parameter, makes no edge. Every edge is sent,
tests' included; a reader that wants one answer decides how many are too many. When a file
changes, the map replaces these edges with its imports. An edge between two whole files that an
agent described by hand is kept.

## Related

[links-graph.md](links-graph.md), [stack.md](stack.md), [fleet.md](fleet.md).
