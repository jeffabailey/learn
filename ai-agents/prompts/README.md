# Validate "How Do I Test Agent Prompts?"

Companion check for the blog post **How Do I Test Agent Prompts?** at
<https://jeffbailey.us/blog/2026/12/12/how-do-i-test-agent-prompts/>.

`validate.py` reads the article's Markdown, takes every code block the article
tells you to write or run, writes the blocks into a new git workspace, and runs
them. It tests the article's own text, so a change to the post is tested the
next time the script runs.

## Layout

```text
validate.py      the checks, one method per claim in the article
fakes/agent.js   stand-in model for promptfoo, with one bad mode per rule
fakes/judge.js   stand-in judge for llm-rubric
```

## What it checks

Offline checks (no model calls) cover Steps 1 to 9 and the Troubleshooting
commands:

* The heredocs, the promptfoo template, the promptfoo config, the Vally files,
  and the workflow are written exactly as the article shows them.
* `promptfoo validate config` accepts the config and rejects a broken one.
* With the stand-in model, the config passes a good agent. Each case fails by
  itself when its rule breaks: no tool call, a tool call on an off-topic
  question, a refund on day 31, and a leaked prompt. The run then exits 100.
* `--repeat 3` grades 12 results, and one failed repeat fails the run.
  `PROMPTFOO_PASS_RATE_THRESHOLD` sets the bar.
* The cache: repeats in one run are separate model calls, the next run replays
  them, and `--no-cache` calls the model again. A local HTTP model counts the
  calls.
* `orders-server.mjs` answers MCP `initialize`, `tools/list`, and `tools/call`.
  `vally lint --strict` passes, and it fails when the prompt file is missing.
* The workflow passes `actionlint`, `act -l` lists the `eval` and `agent-eval`
  jobs, and the `actions/*@v6` tags exist.

Live checks run the article's local models through Ollama (Qwen 3.6 as the
agent, Gemma 4 31B as the judge). They run when Ollama answers at
`--ollama-url` and both models are pulled:

* promptfoo: the suite passes on the real models, with three repeats, and the
  judge gives a reason for each verdict. Without the refund rule, the day-31
  case fails. Without the lookup rule, the status case still passes, as the
  article says, because the model calls the tool anyway.
* Vally: `vally eval --require-pass` passes, and the trajectory records
  `orders-lookup_order` calls. `vally grade` fails tampered replies on every
  grader (`tool-calls` arguments, `output-contains`, and the `prompt` judge),
  exits 1 with `--require-pass`, and exits 0 without it.
* `--act` also runs each CI job in Docker with `act`, as the `self-hosted`
  runner, reaching Ollama through the `OLLAMA_BASE_URL` variable.

## Run

Requirements: Python 3.11 or later, Node.js 22.15 or later, git, `actionlint`,
and `act` on the `PATH`. Docker is needed only for `--act`. The script installs
promptfoo 0.128.0 and Vally CLI 0.23.0 through `npx`. For the live checks:
Ollama with `qwen3.6` and `gemma4:31b` pulled (about 42 GB), on a machine with
about 48 GB of memory.

```bash
python3 validate.py --article ~/Projects/websites/jeffbaileyblog/hugo/content/blog/how-x/how-do-i-test-agent-prompts/index.md
```

Options:

* `--live auto|always|never`: `auto` (the default) runs the live checks when
  Ollama and both models are there. `always` fails them when they aren't.
* `--ollama-url URL`: where Ollama is. The default is `$OLLAMA_BASE_URL`, else
  `http://localhost:11434`. From the `local-dev` VM, use
  `http://host.lima.internal:11434` to reach Ollama on the Mac.
* `--act`: also run the `eval` and `agent-eval` jobs with `act`. The check
  needs the job's eval step to succeed. In testing, `actions/upload-artifact@v6`
  could not upload to act's local artifact server (act 0.2.88), so a failure of
  that step alone is reported in the check's detail, not counted as a failure.
* `--only REGEX`: run only the live checks whose "step: claim" matches, for
  example `--only "agent-eval"`. Offline checks always run.
* `--promptfoo-version`, `--vally-version`: test other tool versions.
* `--keep`: keep the workspace and print its path. `-v`: print each command.

The exit code is 0 when no check fails, 1 when a check fails, and 2 when the
article or a required tool is missing.

Live checks cost no API fees, but they take time: about 40 minutes on an M-series
Mac with 128 GB, most of it in Vally trials and the local judge. The deletion
tests are probabilistic: a case that passes three of three runs without its
rule gets one more run before it counts as too easy, which is what the
article says to do.

## Not covered

These parts of the article need a person, GitHub itself, or your own agent,
so the script does not prove them:

* `promptfoo view` and the look of the results table. The script checks exit
  codes and the JSON output.
* Step 6's calibration: grading 20 replies yourself and counting
  disagreements. The script checks only the `judge-check.json` format.
* The pull-request side of Step 9: the check names on a real pull request, and
  GitHub withholding secrets from forked pull requests. `act` runs the jobs, but
  it is not GitHub.
* Vally's `eval-results.md` pass@k and pass^k report, and `--executor-plugin`.
* The Vally no-guess deletion test. The article says to run it with
  `--runs 10`, because Qwen's guesses are too rare for three trials to show.
  Ten trials on one local Ollama made most judge calls time out in testing,
  so the script does not run it.
* The machine-size and timing claims in the Prerequisites and Assumptions.
