# agent-flight-recorder

**agent-flight-recorder** turns the session logs that Claude Code and OpenAI Codex CLI already write into a single, searchable timeline. See every file the agent read, every change it made, every command it ran, and where things started to fail. It runs entirely offline, needs no API keys, and uses only the Python standard library.

Developers asked for exactly this kind of debugging tool. A [post by @sonuv_dev on X](https://x.com/sonuv_dev/status/2134954645005168922) put it this way: *"Someone should build a flight recorder for coding agents. Record every file read, terminal command, tool call and code modification made by Codex or Claude Code. When something breaks, replay the entire session to identify where things went wrong."*

There's nothing to install into your agent and nothing to enable ahead of time: the tool reads existing transcripts.

## Install

Requires Python 3.9 or newer.

```sh
pip install git+https://github.com/camdenbentley/agent-flight-recorder
```

To run from a checkout without installing:

```sh
PYTHONPATH=src python3 -m agent_flight_recorder sessions --root examples
```

## Quick start

Find your sessions, or try the synthetic examples bundled in this repository:

```console
$ agent-flight-recorder sessions --root examples
SESSION        AGENT   PROJECT      START                    DURATION  EVENTS  ERRORS
-------------  ------  -----------  -----------------------  --------  ------  ------
019b7d20…c0df  codex   weather-cli  2026-12-29 15:50:07 UTC  1m24s     6       1
019b7d20…c0de  codex   shop-api     2026-12-29 15:30:07 UTC  2m27s     8       1
c1a0de01…2e10  claude  shop-api     2026-12-29 15:00:07 UTC  2m48s     14      1
```

Without `--root`, the tool looks in:

- Claude Code: `~/.claude/projects/` (or `$CLAUDE_CONFIG_DIR/projects/`), including subagent transcripts.
- Codex CLI: `~/.codex/sessions/YYYY/MM/DD/` and `~/.codex/archived_sessions/` (or the equivalent under `$CODEX_HOME`).

Anywhere you specify a session, you can pass a file path, a session ID, a unique ID prefix, or `latest`. If you searched with `--root`, pass the same `--root` when selecting a session by ID.

## Usage

### Timeline

```console
$ agent-flight-recorder timeline examples/claude-session.jsonl
claude session c1a0de01-5f2a-4d38-9a61-0c8f3b7d2e10
Project: /home/dev/shop-api | Start: 2026-12-29 15:00:07 UTC | Duration: 2m48s | Events: 14 | Errors: 1

   1  15:00:07  user_prompt        Customers with a 100% discount should pay nothing, but checkout returns an error. Pl…
   2  15:00:14  tool_call          Glob: **/*.py
   3  15:00:28  tool_call          Grep: def apply_discount in /home/dev/shop-api/shop
   4  15:00:42  tool_call          TodoWrite: 2 items — [~] Inspect pricing code; [ ] Fix discount and run tests
   5  15:00:56  file_read          shop/pricing.py
   6  15:01:10  file_read          shop/coupons.py
   7  15:01:24  file_edit          shop/pricing.py
   8  15:01:38  assistant_message  I changed the validation. Running the pricing tests now.
   9  15:01:45  command            python -m pytest -q tests/test_pricing.py [ERROR exit 1]
  10  15:01:59  file_edit          shop/pricing.py (2 edits)
  11  15:02:13  file_write         tests/test_free_checkout.py
  12  15:02:27  command            python -m pytest -q tests/test_pricing.py
  13  15:02:41  tool_call          TodoWrite: 2 items — [x] Inspect pricing code; [x] Fix discount and run tests
  14  15:02:55  assistant_message  Fixed: discounts can be 0 through 100 percent. I added a regression test for a full …
```

Filter the timeline with `--type`, `--path`, `--grep`, and `--errors-only`. Filters can be combined, and step numbers stay the same.

```console
$ agent-flight-recorder timeline examples/claude-session.jsonl --path shop/pricing.py
claude session c1a0de01-5f2a-4d38-9a61-0c8f3b7d2e10
Project: /home/dev/shop-api | Start: 2026-12-29 15:00:07 UTC | Duration: 2m48s | Events: 14 | Errors: 1

   5  15:00:56  file_read          shop/pricing.py
   7  15:01:24  file_edit          shop/pricing.py
  10  15:01:59  file_edit          shop/pricing.py (2 edits)
```

Other examples:

```sh
agent-flight-recorder timeline latest --errors-only
agent-flight-recorder timeline latest --type changes,command --verbose
agent-flight-recorder timeline latest --grep "pytest|unittest" --json
```

The terminal output is colored when connected to a terminal. All times are UTC.

### Files

List every file touched in a session:

```console
$ agent-flight-recorder files examples/claude-session.jsonl
FILE                         READS  CHANGES  FAILED  FIRST  LAST
---------------------------  -----  -------  ------  -----  ----
shop/pricing.py              1      2        0       5      10
shop/coupons.py              1      0        0       6      6
tests/test_free_checkout.py  0      1        0       11     11
```

Failed operations are counted under `FAILED` and are not counted as successful reads or changes.

### Blame

Find which sessions changed a file, across both agents, and show the recorded diffs:

```console
$ agent-flight-recorder blame shop/checkout.py --root examples --limit 1
2026-12-29 15:31:52 UTC  codex 019b7d20-0000-7000-8000-00000000c0de  step 6  edit  shop/checkout.py
    --- a/shop/checkout.py
    +++ b/shop/checkout.py
    @@
    +MINIMUM_ORDER = 500
    +
     def checkout(total):
```

A path matches exactly, as a suffix of whole path components (`checkout.py` matches `shop/checkout.py`), or as a glob (`"tests/*.py"`).

### Replay

With no range, `replay` diagnoses the first failure and shows the edits just before it:

```console
$ agent-flight-recorder replay examples/claude-session.jsonl
claude session c1a0de01-5f2a-4d38-9a61-0c8f3b7d2e10
Project: /home/dev/shop-api | Start: 2026-12-29 15:00:07 UTC | Duration: 2m48s | Events: 14 | Errors: 1

First failure: step 9

User request:
   1  15:00:07  user_prompt        Customers with a 100% discount should pay nothing, but checkout returns an error. Please fix it.

Recent changes before the failure:
   7  15:01:24  file_edit          shop/pricing.py
      diff:
        --- a/shop/pricing.py
        +++ b/shop/pricing.py
        @@ -1,4 +1,4 @@
         def apply_discount(total, percent):
        -    if not percent or percent >= 100:
        +    if percent > 100:
                 raise ValueError('invalid discount')
        -    return round(total * (100 - percent) / 100)
        +    return round(total * (100 - percent) / 10)
      output:
        The file /home/dev/shop-api/shop/pricing.py has been updated successfully.

Other immediately preceding steps:
   6  15:01:10  file_read          shop/coupons.py
   8  15:01:38  assistant_message  I changed the validation. Running the pricing tests now.

Failing step:
   9  15:01:45  command            python -m pytest -q tests/test_pricing.py [ERROR exit 1]
      command:
        python -m pytest -q tests/test_pricing.py
      error output:
        Exit code 1
        F.F..                                                                    [100%]
        FAILED tests/test_pricing.py::test_half_price - assert 1000 == 500
        2 failed, 3 passed in 0.08s

The same action later succeeded at step 12.
```

Use `--failure N` to inspect a different failure. Use `--from` and `--to` to walk through a range and see the accumulated state:

```console
$ agent-flight-recorder replay examples/codex-session.jsonl --from 5 --to 5
codex session 019b7d20-0000-7000-8000-00000000c0de
Project: /home/dev/shop-api | Start: 2026-12-29 15:30:07 UTC | Duration: 2m27s | Events: 8 | Errors: 1
Replay shows recorded activity; it never executes commands or changes files.

   5  15:31:31  command            python -m pytest -q tests/test_checkout.py [ERROR exit 1]
      command:
        python -m pytest -q tests/test_checkout.py
      error output:
        FAILED tests/test_checkout.py::test_checkout - NameError: name 'MINIMUM_ORDER' is not defined
        1 failed in 0.04s

--- State after step 5 ---
Files read: 1 | Files changed: 2 (shop/checkout.py, docs/minimum-order.md)
Commands: 3 | Failures: 5
```

For an interactive walkthrough:

```sh
agent-flight-recorder replay latest --interactive
```

Replay only reads the log. It never runs recorded commands or modifies your project.

### Subagents and resumed sessions

Add `--include-subagents` to `timeline`, `files`, `replay`, or `export` to merge Claude Code's `<session>/subagents/` transcripts, including nested ones, into one chronological timeline. Each event keeps its source, and subagent activity is counted in file summaries and failure diagnosis.


Use `--merge SESSION` (repeatable) to include another Claude Code or Codex session. When resumed or forked Claude Code sessions copy earlier records, records with the same UUID appear only once.

```sh
agent-flight-recorder timeline ~/.claude/projects/my-project/SESSION.jsonl --include-subagents
agent-flight-recorder replay latest --include-subagents
agent-flight-recorder export first.jsonl --merge second.jsonl --format html -o session-report.html
```

An unreadable subagent transcript is skipped with a warning. `latest` selects the most recent main session rather than one of its subagent transcripts.

### Export

```sh
agent-flight-recorder export latest --format html --redact -o session-report.html
agent-flight-recorder export latest --format md -o session-report.md
agent-flight-recorder export latest --format json > session-report.json
```

The HTML report is a single self-contained file with search, type filters, diff highlighting, and a summary of the first failure. It loads no external resources. Exports accept the same filters as `timeline`.

## Options

`timeline`, `files`, `replay`, and `export` also accept `--include-subagents` and `--merge SESSION`; see [Subagents and resumed sessions](#subagents-and-resumed-sessions).

### Common options

These go after the subcommand and work with every command.

| Option | Description |
|---|---|
| `--root PATH` | Search this file or directory instead of the default locations. Repeatable. Supports `.jsonl` and `.jsonl.gz`. |
| `--agent auto\|claude\|codex` | Filter discovery by agent, or force a format for a given file (default: `auto`). |
| `--color auto\|always\|never` | Colorize output. `auto` colors terminals and respects `NO_COLOR`. |
| `--redact` | Mask common secrets, such as tokens, private keys, and password assignments. |
| `--quiet` | Suppress warnings about malformed log lines. |

### Command options

| Command | Option | Description |
|---|---|---|
| `sessions` | `--project TEXT` | Only sessions whose project path contains TEXT (case-insensitive). |
| `sessions` | `--errors-only` | Only sessions with errors. |
| `sessions` | `--limit N` | Maximum sessions to list; `0` lists all (default: 20). |
| `sessions` | `--full` | Also print each session's title and file path. |
| `timeline`, `export` | `--type TYPE` | Event types, comma-separated or repeated. Aliases: `changes`, `messages`, `reads`. |
| `timeline`, `export` | `--path PATH` | Only events touching this path or glob. |
| `timeline`, `export` | `--grep REGEX` | Search messages, inputs, commands, diffs, and output; case-insensitive by default. |
| `timeline`, `export` | `--case-sensitive` | Make `--grep` case-sensitive. |
| `timeline`, `export` | `--errors-only` | Only failed events. |
| `timeline`, `export` | `--include-metadata` | Include hidden context and bookkeeping records. |
| `timeline` | `-v`, `--verbose` | Show details, diffs, and output for each event. |
| `timeline` | `--limit N` | Maximum events; `0` shows all. |
| `timeline` | `--width N` | Line width; `0` disables truncation. |
| `files` | `--path PATH` | Only matching files. |
| `files` | `--changed` | Only files that were written, edited, or deleted. |
| `blame` | `--session SESSION` | Search only one session. |
| `blame` | `--project TEXT` | Only sessions in matching projects. |
| `blame` | `--include-failed` | Include failed change attempts. |
| `blame` | `--no-diff` | Omit diffs. |
| `blame` | `--limit N` | Show only the latest N changes; `0` shows all. |
| `replay` | `--from N`, `--to N` | Replay an inclusive range of steps. |
| `replay` | `--diagnose` | Show the first failure (the default when no range is given). |
| `replay` | `--failure N` | Diagnose the failure at step N. |
| `replay` | `--context N` | Number of preceding edits to show (default: 3). |
| `replay` | `-i`, `--interactive` | Step through: Enter for next, `b` back, `n` next failure, a number to jump, `q` quit. |
| `replay` | `--max-lines N` | Maximum lines per detail section; `0` shows all (default: 40). |
| `export` | `--format md\|html\|json` | Output format. Defaults to the extension of `--output`, otherwise `md`. |
| `export` | `-o`, `--output FILE` | Write to a file instead of stdout. |
| `export` | `--force` | Overwrite an existing output file. The input session is never overwritten. |
| all except `export` | `--json` | Print JSON. |

Use `agent-flight-recorder COMMAND --help` for details. Exit status is 0 on success and 2 for errors such as a missing or ambiguous session.

## Supported formats

| Agent | Records handled |
|---|---|
| Claude Code | `user` and `assistant` messages; `tool_use` calls including Read, Edit, Write, MultiEdit, NotebookEdit, Bash, Grep, Glob, and TodoWrite; `tool_result` blocks with `is_error`; `toolUseResult.structuredPatch` diffs. |
| OpenAI Codex CLI | `session_meta`, `turn_context`, and `response_item` messages, function calls, custom tool calls, and local shell calls; `shell`, `exec_command`, and `apply_patch`; mirrored `exec_command_end` and `patch_apply_end` events; newer `item_completed` records and code-mode `exec` scripts; `codex exec --json` streams. |

Normalized event types are `user_prompt`, `assistant_message`, `file_read`, `file_write`, `file_edit`, `command`, `tool_call`, `error`, and `generic`. A failed command or tool call keeps its original type and is marked with `is_error`, so `--errors-only` finds it.

Codex often records the same action twice, once for the model and once for the interface. The parser merges these duplicates. Unknown record types are kept as `generic` events. Malformed or truncated lines, such as the last line of a session that is still being written, produce a warning and are skipped.

Limitations:

- These log formats are not stable public APIs and vary between agent versions.
- Files read through the shell are inferred only for simple commands such as `cat`, `head`, `tail`, and `sed -n`.
- Events stay in the order they were recorded. Abandoned branches from rewound Claude Code conversations are not removed.
- Output is stored as excerpts, and long diffs are truncated.
- The first failure is a starting point for investigation, not proof of the root cause.

## Privacy and safety

Session logs can contain source code, prompts, and credentials. The tool itself makes no network requests. Control characters from logs are stripped from terminal output, and HTML exports escape log content. On POSIX systems, report files are created with owner-only permissions.

`--redact` applies best-effort pattern matching. Review any report before sharing it.

## Library usage

```python
from agent_flight_recorder import load_session
from agent_flight_recorder.analysis import file_summary

session = load_session("examples/codex-session.jsonl")
for event in session.events:
    if event.type == "command":
        print(event.step, event.command, event.exit_code)

for file in file_summary(session):
    print(file["path"], file["reads"], file["writes"] + file["edits"] + file["deletes"])
```

`export_session(session, "html")` in `agent_flight_recorder.render` returns a report as a string, and `session.to_dict()` returns a JSON-serializable dictionary.

## Examples

The files in `examples/` are synthetic and contain no real user data:

- `examples/claude-session.jsonl`: a Claude Code session that introduces a bug, sees a test fail, and fixes it.
- `examples/codex-session.jsonl`: a Codex session using shell calls and `apply_patch`.
- `examples/codex-code-mode.jsonl`: a newer Codex session using code mode and `item_completed` records.

## Contributing

Issues and pull requests are welcome. Please include a sanitized sample log when adding support for a new record format.

```sh
python -m pip install -e .
PYTHONPATH=src python -W error -m unittest discover -s tests
```

Keep the project compatible with Python 3.9 and free of third-party runtime dependencies.

## License

[MIT](LICENSE) © 2026 Camden Bentley
