<!-- graphban-corpus GRPH-P151 baseline v1.0 -->

## Problem

The project owner, setting up a new repository on 2026-12-25, reported that gban's text output is really hard to read. It should be easy to understand what is going on and what they need to do.

Observed that day with gban 0.8.45rc8:

- `gban adopt` prints its plan as a file-by-file list. One line lists about 60 project ids, most of them bench projects. The decision being asked for is not set apart from the detail.
- `gban doctor` prints about 90 lines. It embeds the whole `gbfleet doctor` report, with passing checks at the same weight as failures. The failures are in the middle, several lines repeat their own fix, and unrelated repositories' fleet services are listed.
- `gban seats` printed 2,398 seats, most of them expired or belonging to finished waves.
- Most commands open with a poll line ("last poll ... at d612bed44; not checked against the server again within the hour") that asks nothing of the reader.
- Messages explain internal reasoning, and next steps are written inside sentences rather than on their own line.

The author accepted the proposed layout and these three answers ("yes thats a good first pass"). They are written in Output layout.

The author agreed to all four recommendations ("Agreed"). They are written in When things go wrong.

## Goals

- A person can tell from the first line whether the command worked.
- Anything the person must do is a command on its own line that can be copied and run as printed.
- Problems come before details, and passing checks are summarised.
- All gban commands share one layout.

## Non-goals

- Changing what any command does, its exit codes or its prompts' meaning.
- Changing the content of existing `--json` output.
- A full-screen terminal interface.
- Redesigning `gbfleet`'s own output when it is run directly.

## Output layout

Human output has up to four parts, in this order:

1. Result: one line saying what happened or what will happen, naming the project as id and tag.
2. Needs attention: one entry per problem, in plain words, each with its fix.
3. Details: short grouped facts, summarised by count where a list is long.
4. Next: the command or commands to run, one per line.

An empty part is left out entirely, including Needs attention. When nothing is wrong, the first line says everything is fine.

A long list of live entries shows the 20 most recently active, then a count of the rest and the flag that shows them.

Next prints one command per line, in the order to run them, each with a few words on what it does. It never joins several steps into one combined command. `adopt` normally shows just one. When there is more than one, the shared module prints a sequence of separate commands, never a composite one, and the few words beside each command say which step it is.

When a fix takes several steps, gban prints only the steps that can be run now, in order. If a later step needs something an earlier one produces, such as a new key or id, the earlier command's own Next gives the following one. A printed command never has a blank to fill in.

One shared module renders this layout. Commands hand it structured results rather than printing their own text. Every command passes its result in one small fixed structure with four fields: result, problems, details and next steps. Each problem carries its own fix. It uses the Python standard library only, since gban has no dependencies.

## Commands

- `adopt`: the plan says which project will be created or used, then summarises by group what changes in the repository, in home config and in services. `--verbose` lists each file.
- `doctor`: the summary counts passes, and only failures and unchecked items that matter to this repository are listed. The embedded fleet report is shown in full with `--verbose`.
- `seats`, `agents` and `keys`: live entries are listed by default, with a count of the rest and the flag that shows them.
- `login`, `whoami` and `setup`: the project, how it was chosen and the next step.
- Every other command moves to the shared layout.

## Terminal behaviour

Colour and symbols are used only when output goes to a terminal, and never carry meaning that the words do not. `NO_COLOR` is respected. Piped output is plain text. Text wraps to the terminal width, but a command to copy is never wrapped.

## When things go wrong

When a command fails partway, the first line says it stopped and at which step. Needs attention says why, Details lists what was already done, and Next gives the command to continue or undo. An unreachable server or an expired sign-in gets the same layout, never a raw error dump.

Each printed command line is one plain command, with no pipes or shell syntax. If the fix is not a command, such as asking a project owner for access, gban says so in a sentence.

Each command decides what counts as a problem, and the shared module only prints it. Something is a problem if it stopped the command, or will stop the person working in this repository. Checks that could not run are listed as "not checked" and are never counted as passes.

The 25-line limit on the `adopt` plan covers the whole output. Changes are grouped and counted, so a large repository does not make it longer. Problems are never cut to fit, so a plan with several can run over.

## Acceptance

- Every gban command's human output goes through the shared module, and a test fails when a command prints human output another way.
- The first line of every command's result states the outcome.
- Every fix and next step is on its own line, and a test parses each printed gban command through gban's own argument parser.
- No printed command contains a pipe or other shell syntax, and a fix that is not a command is printed as a sentence.
- A command that fails partway names the step it stopped at in its first line, lists what was already done, and gives the command to continue or undo. A test covers `gban adopt` failing after the project is created.
- An unreachable server and an expired sign-in are each printed in the shared layout, with no traceback.
- Checks that could not run are printed as "not checked" and are not included in the count of passes.
- `gban doctor` with no failures prints at most 15 lines, and with failures lists them before any passing detail.
- `gban doctor` lists only fleet services for this repository by default, and gives the count of failing services elsewhere.
- `gban adopt` prints a default plan of at most 25 lines in total for a repository with no Graphban files and no problems, and `--verbose` lists every file it will change.
- `gban seats`, `gban agents` and `gban keys` list the 20 most recently active live entries by default and state how many are hidden and how to show them.
- No default output lists more than 10 project ids; it gives the count and how to list the rest.
- The poll line is shown only when the poll failed or changed something.
- Existing `--json` fields, exit codes and values are unchanged, checked by tests.
- With `NO_COLOR` set, or with output piped, no escape codes are printed.
- Snapshot tests hold the printed output of `login`, `whoami`, `setup`, `adopt` and `doctor` for a success and a failure of each.
